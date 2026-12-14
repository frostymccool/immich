import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:connectivity_plus/connectivity_plus.dart';
import 'package:crypto/crypto.dart';
import 'package:flutter/services.dart';
import 'package:geolocator/geolocator.dart';
import 'package:hooks_riverpod/hooks_riverpod.dart';
import 'package:immich_mobile/domain/models/copyparty/copyparty_models.dart';
import 'package:immich_mobile/domain/models/store.model.dart';
import 'package:immich_mobile/entities/store.entity.dart';
import 'package:immich_mobile/infrastructure/repositories/copyparty_receipt.repository.dart';
import 'package:immich_mobile/providers/api.provider.dart';
import 'package:immich_mobile/providers/infrastructure/db.provider.dart';
import 'package:immich_mobile/providers/infrastructure/settings.provider.dart';
import 'package:immich_mobile/repositories/secure_storage.repository.dart';
import 'package:immich_mobile/repositories/upload.repository.dart';
import 'package:immich_mobile/services/copyparty/copyparty_auto_folder.dart';
import 'package:immich_mobile/services/copyparty/copyparty_camera_info.dart';
import 'package:immich_mobile/services/copyparty/copyparty_error_advice.dart';
import 'package:immich_mobile/services/copyparty/copyparty_file_pairer.dart';
import 'package:immich_mobile/services/copyparty/copyparty_foreground_service.dart';
import 'package:immich_mobile/services/copyparty/copyparty_logger.dart';
import 'package:immich_mobile/services/copyparty/copyparty_network_watch.dart';
import 'package:immich_mobile/services/copyparty/copyparty_run_rules.dart';
import 'package:immich_mobile/services/copyparty/copyparty_saved_hashes.dart';
import 'package:immich_mobile/services/copyparty/copyparty_source_delete.dart';
import 'package:immich_mobile/services/copyparty/copyparty_staging.service.dart';
import 'package:immich_mobile/services/copyparty/copyparty_uploader.service.dart';
import 'package:immich_mobile/services/copyparty/immich_bridge_status.service.dart';
import 'package:openapi/api.dart';
import 'package:package_info_plus/package_info_plus.dart';
import 'package:path_provider/path_provider.dart';
import 'package:wakelock_plus/wakelock_plus.dart';

const _copypartyPasswordKey = 'copyparty_password';
const _copypartyTestPasswordKey = 'copyparty_test_password';

/// Returns the Immich asset id if a file with this content already exists in
/// Immich (matched by CHECKSUM, decision B), or null if not present. Returns
/// the sentinel 'present' when Immich confirms a duplicate but gives no id.
/// Throws on network/API failure so callers can show an error state.
Future<String?> immichAssetIdByChecksum(AssetsApi api, String localPath) async {
  // Immich identifies content by SHA-1 (base64). STREAM the hash — these are
  // memory-card videos that can be multiple GB; readAsBytes would OOM.
  final sink = _DigestSink();
  final input = sha1.startChunkedConversion(sink);
  await for (final chunk in File(localPath).openRead()) {
    input.add(chunk);
  }
  input.close();
  return immichAssetIdBySha1(api, base64.encode(sink.value!.bytes), localPath);
}

/// Same as [immichAssetIdByChecksum] with the SHA-1 already known (saved at upload): no file read.
Future<String?> immichAssetIdBySha1(AssetsApi api, String sha1b64, String localPath) async {
  final resp = await api.checkBulkUpload(
    AssetBulkUploadCheckDto(
      assets: [AssetBulkUploadCheckItem(checksum: sha1b64, id: localPath)],
    ),
  );
  if (resp == null || resp.results.isEmpty) {
    return null;
  }
  final r = resp.results.first;
  // 'reject' means the content is already in Immich (duplicate). Treat ANY
  // reject as present even if the server omits/nulls the asset id.
  if (r.action == AssetUploadAction.reject) {
    return r.assetId.isPresent ? (r.assetId.value ?? 'present') : 'present';
  }
  return null;
}

/// Captures the final Digest from a chunked hash conversion.
class _DigestSink implements Sink<Digest> {
  Digest? value;
  @override
  void add(Digest data) => value = data;
  @override
  void close() {}
}

// ---------------------------------------------------------------------------
// Service providers
// ---------------------------------------------------------------------------

/// Shared diagnostic logger — single instance so the settings screen can read
/// the same file the uploader writes to.
final copypartyLoggerProvider = Provider<CopypartyLogger>((ref) => CopypartyLogger.instance);

/// Verifies uploads from hashes saved at upload time instead of re-reading the card each time.
final savedHashVerifierProvider = Provider<SavedHashVerifier>((ref) {
  final staging = ref.watch(copypartyStagingProvider);
  return SavedHashVerifier(
    uploader: ref.watch(copypartyUploaderProvider),
    repo: ref.watch(copypartyReceiptRepositoryProvider),
    stagedCopyPath: (path) async => (await staging.findValidStaged(path))?.path,
    log: ref.watch(copypartyLoggerProvider).log,
  );
});

const _placeNameChannel = MethodChannel('immich/place_name');

/// Names import folders `<Place> <YYYY-MM-DD> <Camera>`. The place is the CITY from Android's built-in geocoder
/// (the user chose this: Immich's own geodata names only the nearest small place, e.g. a district instead of the
/// city). Only a position rounded to about 1 km is sent, once per day of footage. The user's own Immich server
/// (`/map/reverse-geocode`) is asked too: its nearest place is offered as an alternative and stands in when
/// the phone has no geocoder.
final autoFolderServiceProvider = Provider<AutoFolderService>((ref) {
  final log = ref.watch(copypartyLoggerProvider);
  return AutoFolderService(
    readInfo: CameraInfoReader().read,
    placeNames: (lat, lon) async {
      final rLat = double.parse(lat.toStringAsFixed(2));
      final rLon = double.parse(lon.toStringAsFixed(2));
      Map<String, Object?>? phone;
      try {
        phone = await _placeNameChannel.invokeMapMethod<String, Object?>('cityAt', {'lat': rLat, 'lon': rLon});
      } catch (e) {
        log.log('auto folders: phone geocoder unavailable ($e)');
      }
      MapReverseGeocodeResponseDto? immich;
      try {
        immich = (await ref.read(apiServiceProvider).mapApi.reverseGeocode(rLat, rLon))?.firstOrNull;
      } catch (e) {
        log.log('auto folders: Immich place lookup failed ($e)');
      }
      // Best first: the city, Immich's nearest place, the district, the county, the state.
      return [
        phone?['city'],
        immich?.city,
        phone?['district'],
        phone?['county'],
        phone?['area'] ?? immich?.state,
      ].whereType<String>().where((n) => n.trim().isNotEmpty).toList();
    },
    phoneLocation: _phoneLocationForImport,
    placesOnDay: (day) async {
      // The user's own photos taken that (local) day, from their own Immich server: no third party.
      final start = DateTime.parse(day);
      final res = await ref
          .read(apiServiceProvider)
          .searchApi
          .searchAssets(
            MetadataSearchDto(
              takenAfter: Optional.present(start.toUtc()),
              takenBefore: Optional.present(start.add(const Duration(days: 1)).toUtc()),
              withExif: const Optional.present(true),
              size: const Optional.present(250),
            ),
          );
      final cities = <String, int>{};
      final areas = <String, int>{};
      for (final a in res?.assets.items ?? const <AssetResponseDto>[]) {
        final exif = a.exifInfo.isPresent ? a.exifInfo.value : null;
        final city = exif != null && exif.city.isPresent ? exif.city.value : null;
        final state = exif != null && exif.state.isPresent ? exif.state.value : null;
        if (city != null && city.trim().isNotEmpty) {
          cities[city] = (cities[city] ?? 0) + 1;
        }
        if (state != null && state.trim().isNotEmpty) {
          areas[state] = (areas[state] ?? 0) + 1;
        }
      }
      List<String> byCount(Map<String, int> m) =>
          (m.entries.toList()..sort((x, y) => y.value - x.value)).map((e) => e.key).toList();
      return [...byCount(cities), ...byCount(areas)];
    },
    log: log.log,
  );
});

/// The phone's position for naming an import folder: a recent last-known fix, else a quick coarse one.
/// Asks for location permission once if it was never asked; returns null when it is refused or off.
Future<(double, double)?> _phoneLocationForImport() async {
  if (!await Geolocator.isLocationServiceEnabled()) {
    return null;
  }
  var permission = await Geolocator.checkPermission();
  if (permission == LocationPermission.denied) {
    permission = await Geolocator.requestPermission();
  }
  if (permission == LocationPermission.denied || permission == LocationPermission.deniedForever) {
    return null;
  }
  final last = await Geolocator.getLastKnownPosition();
  if (last != null && DateTime.now().difference(last.timestamp) < const Duration(hours: 2)) {
    return (last.latitude, last.longitude);
  }
  final pos = await Geolocator.getCurrentPosition(
    locationSettings: const LocationSettings(accuracy: LocationAccuracy.low, timeLimit: Duration(seconds: 10)),
  );
  return (pos.latitude, pos.longitude);
}

final copypartyUploaderProvider = Provider<CopypartyUploaderService>((ref) {
  final allowSelfSigned = ref.watch(appConfigProvider.select((c) => c.copyparty.allowSelfSignedCert));
  final username = ref.watch(appConfigProvider.select((c) => c.copyparty.username));
  // No explicit `client:` here (unlike before) — letting the service build its
  // own means it owns the client and resetConnection() can actually swap it
  // out later (see CopypartyUploaderService.resetConnection).
  final service = CopypartyUploaderService(
    logger: ref.watch(copypartyLoggerProvider),
    acceptSelfSignedCert: allowSelfSigned,
    username: username,
  );
  ref.onDispose(service.dispose);
  return service;
});

final copypartyReceiptRepositoryProvider = Provider<CopypartyReceiptRepository>(
  (ref) => CopypartyReceiptRepository(ref.watch(driftProvider)),
);

/// Local-staging service (batch: item 4). Stages into a dedicated subfolder of
/// app documents so staged copies survive an app restart (enabling resume) —
/// unlike the temp dir, which the OS may evict.
final copypartyStagingProvider = Provider<CopypartyStagingService>((ref) {
  return CopypartyStagingService(
    ref.watch(copypartyUploaderProvider),
    logger: ref.watch(copypartyLoggerProvider),
    stagingDirProvider: () async {
      final docs = await getApplicationDocumentsDirectory();
      return Directory('${docs.path}/copyparty_staging');
    },
  );
});

// ---------------------------------------------------------------------------
// Optional copyparty-immich-bridge status (informational only)
// ---------------------------------------------------------------------------

final immichBridgeStatusServiceProvider = Provider.autoDispose<ImmichBridgeStatusService>((ref) {
  final service = ImmichBridgeStatusService();
  ref.onDispose(service.dispose);
  return service;
});

/// The signed-in person's Immich access token, used only to ask the bridge for that person's own status.
String? currentImmichAccessToken() => Store.tryGet(StoreKey.accessToken);

/// Live status of the optional bridge. autoDispose: it only runs (and polls
/// every 15s) while a widget is actually watching it — never in the background,
/// never at app start — and never throws, so the bridge being down or
/// unconfigured cannot affect any other app function.
final immichBridgeStatusProvider = FutureProvider.autoDispose<BridgeStatus>((ref) async {
  final url = ref.watch(appConfigProvider.select((c) => c.copyparty.bridgeUrl));
  final service = ref.watch(immichBridgeStatusServiceProvider);
  var disposed = false;
  Timer? timer;
  ref.onDispose(() {
    disposed = true;
    timer?.cancel();
  });
  final result = await service.fetch(url, immichToken: currentImmichAccessToken());
  if (!disposed && result.health != BridgeHealth.disabled && result.health != BridgeHealth.invalidUrl) {
    timer = Timer(const Duration(seconds: 15), ref.invalidateSelf);
  }
  return result;
});

// ---------------------------------------------------------------------------
// Password (stored in secure storage, not AppConfig)
// ---------------------------------------------------------------------------

final copypartyPasswordProvider = FutureProvider<String>((ref) async {
  final storage = ref.watch(secureStorageRepositoryProvider);
  return await storage.read(_copypartyPasswordKey) ?? '';
});

/// A SEPARATE, delete-capable credential — debug-mode only, never used by the
/// normal import/cleanup flow. Deliberately kept apart from
/// [copypartyPasswordProvider] (which the app authenticates uploads with) so a
/// future scripted test harness can drive destructive scenarios (repeat
/// upload/delete cycles) without ever touching the credential real imports
/// depend on.
final copypartyTestPasswordProvider = FutureProvider<String>((ref) async {
  final storage = ref.watch(secureStorageRepositoryProvider);
  return await storage.read(_copypartyTestPasswordKey) ?? '';
});

// ---------------------------------------------------------------------------
// Pending cleanup (uploaded files not yet deleted from device)
// ---------------------------------------------------------------------------

final pendingCleanupProvider = FutureProvider<List<CopypartyReceipt>>((ref) async {
  // Only files whose local source STILL EXISTS are pending cleanup, so the
  // settings badge count matches what the cleanup page actually lists (item 4).
  // This is a DISPLAY-ONLY filter — we must NOT mark a receipt sourceDeleted
  // here: on removable SD/USB media an unmounted card makes exists() return
  // false transiently, and persisting that would permanently drop a file that
  // is still physically present from cleanup (review: BLOCKER). "Not mounted"
  // is not "deleted".
  final repo = ref.watch(copypartyReceiptRepositoryProvider);
  final all = await repo.getUndeleted();
  final existing = <CopypartyReceipt>[];
  for (final r in all) {
    if (File(r.localPath).existsSync()) {
      existing.add(r);
    }
  }
  return existing;
});

// ---------------------------------------------------------------------------
// Import session state
// ---------------------------------------------------------------------------

enum ImportSessionStep { idle, scanning, options, uploading, complete }

class ImportSessionState {
  final ImportSessionStep step;
  final String? directoryPath;
  final List<UploadSet> uploadSets;
  final int completedFiles;
  final int totalFiles;
  final int scannedFiles;
  final String? errorMessage;

  /// Set when the phone cannot reach copyparty (checked before a batch and after a network-type
  /// failure): what the user must do, then the detail line. Kept until the next successful check.
  final String? connectionProblem;

  /// True while the upload is automatically waiting for the network to come back ("Waiting for
  /// network"); [connectionProblem] then holds what is happening. False with a [connectionProblem]
  /// means "Needs attention".
  final bool networkWaiting;

  /// A one-time note for the whole run (for example: originals cannot be deleted from this card).
  final String? notice;

  /// Files the scan left out because they are not really photos or videos (named like them), in words.
  final String? leftOutNote;

  /// When the next automatic reachability check runs while [networkWaiting].
  final DateTime? nextNetworkCheckAt;

  /// The file paths the user chose to upload this run. Null until upload
  /// starts (= "all"). The progress screen filters to these so deselected
  /// files are not listed during upload.
  final Set<String>? selectedPaths;

  /// True when the run reached the completion screen because the user STOPPED
  /// it (not because everything finished). Drives the "Upload stopped" header
  /// and the Resume option. (items 2/3)
  final bool cancelled;

  /// True when the user PAUSED the run: the loop has exited but the session
  /// stays on the progress page with a Resume control. (batch3 item 6)
  final bool paused;

  /// The user paused only the copying from the memory card: files already in the phone cache keep
  /// uploading, and the run waits when none are left.
  final bool cardPaused;

  /// The user paused only the uploads: the memory card keeps copying into the phone cache (up to
  /// its size limit).
  final bool uploadsPaused;

  /// Live bytes currently sitting in the on-device staging cache, refreshed at
  /// staging/discard transitions during an import so the progress page can
  /// show the cache filling up and draining in near-real-time.
  final int cacheUsedBytes;

  const ImportSessionState({
    this.step = ImportSessionStep.idle,
    this.directoryPath,
    this.uploadSets = const [],
    this.completedFiles = 0,
    this.totalFiles = 0,
    this.scannedFiles = 0,
    this.errorMessage,
    this.selectedPaths,
    this.cancelled = false,
    this.paused = false,
    this.cardPaused = false,
    this.uploadsPaused = false,
    this.cacheUsedBytes = 0,
    this.connectionProblem,
    this.networkWaiting = false,
    this.notice,
    this.leftOutNote,
    this.nextNetworkCheckAt,
  });

  ImportSessionState copyWith({
    ImportSessionStep? step,
    String? directoryPath,
    List<UploadSet>? uploadSets,
    int? completedFiles,
    int? totalFiles,
    int? scannedFiles,
    String? errorMessage,
    Set<String>? selectedPaths,
    bool? cancelled,
    bool? paused,
    bool? cardPaused,
    bool? uploadsPaused,
    int? cacheUsedBytes,
    String? connectionProblem,
    bool clearConnectionProblem = false,
    bool? networkWaiting,
    DateTime? nextNetworkCheckAt,
    String? notice,
    bool clearNotice = false,
    String? leftOutNote,
    bool clearLeftOutNote = false,
  }) => ImportSessionState(
    step: step ?? this.step,
    directoryPath: directoryPath ?? this.directoryPath,
    uploadSets: uploadSets ?? this.uploadSets,
    completedFiles: completedFiles ?? this.completedFiles,
    totalFiles: totalFiles ?? this.totalFiles,
    scannedFiles: scannedFiles ?? this.scannedFiles,
    errorMessage: errorMessage,
    selectedPaths: selectedPaths ?? this.selectedPaths,
    cancelled: cancelled ?? this.cancelled,
    paused: paused ?? this.paused,
    cardPaused: cardPaused ?? this.cardPaused,
    uploadsPaused: uploadsPaused ?? this.uploadsPaused,
    cacheUsedBytes: cacheUsedBytes ?? this.cacheUsedBytes,
    connectionProblem: clearConnectionProblem ? null : (connectionProblem ?? this.connectionProblem),
    networkWaiting: clearConnectionProblem ? false : (networkWaiting ?? this.networkWaiting),
    notice: clearNotice ? null : (notice ?? this.notice),
    leftOutNote: clearLeftOutNote ? null : (leftOutNote ?? this.leftOutNote),
    nextNetworkCheckAt: clearConnectionProblem || networkWaiting == false
        ? null
        : (nextNetworkCheckAt ?? this.nextNetworkCheckAt),
  );

  int get totalBytes => uploadSets.fold(0, (s, u) => s + u.totalBytes);
}

class ImportSessionNotifier extends StateNotifier<ImportSessionState> {
  final CopypartyUploaderService _uploader;
  final CopypartyReceiptRepository _receiptRepo;
  final UploadRepository _immichUploadRepo;
  final Ref _ref;

  CopypartyLogger get _log => _ref.read(copypartyLoggerProvider);
  CopypartyStagingService get _staging => _ref.read(copypartyStagingProvider);

  ImportSessionNotifier(this._uploader, this._receiptRepo, this._immichUploadRepo, this._ref)
    : super(const ImportSessionState());

  /// Cache read-ahead (cache-size feature). Files are copied from the card into
  /// the phone cache ahead of the upload loop, up to the configured cache
  /// budget, so uploads never wait on the slow card.
  ///
  /// - `_inFlightStaging` dedups by source path so the upload loop and the
  ///   read-ahead filler never copy the same file twice (they share one future).
  /// - `_stageLock` serialises the card so only ONE file is ever copied at a
  ///   time (the card is a serial device — two concurrent reads would thrash it).
  /// - `_cacheFillFuture` is the single read-ahead loop; it exits when the cache
  ///   is full or nothing is left to stage, and is restarted after a discard.
  final Map<String, Future<HashedFile?>> _inFlightStaging = {};
  Future<void>? _stageLock;
  Future<void>? _cacheFillFuture;
  // The file the upload loop is currently handling. Excluded from the read-ahead
  // filler so it can't re-stage the exact file the loop is uploading (or reading
  // direct on the staging-failed fallback) → no concurrent same-file card read.
  // (concurrency finding 2)
  String? _uploadingPath;

  /// Completed when the user cancels the in-progress upload. The uploader
  /// races its in-flight chunk POST against this, and the per-file loop checks
  /// it between files, so cancellation takes effect promptly even on a stalled
  /// connection.
  Completer<void>? _uploadCancelToken;

  /// Periodic MEM tick for the whole session, not just each file's start. A
  /// single multi-GB file can take 10+ minutes to upload, during which
  /// _logMemory('start ...') never fires again — leaving zero memory telemetry
  /// for the exact window a silent kill tends to happen in. This is what will
  /// finally show whether RSS climbs toward a ceiling before a kill (real
  /// memory pressure) or stays flat (a kill unrelated to our own footprint).
  Timer? _heartbeatTimer;

  /// True for the entire lifetime of one startUpload() invocation, including its
  /// teardown (which now awaits an in-flight prefetch). Gates every entry point
  /// so a SECOND upload loop can never start while one is active — which would
  /// otherwise clobber the shared cancel token and leak an uncancellable
  /// background loop. (concurrency review finding 1/4)
  bool _uploadRunning = false;

  bool get isCancelling => _uploadCancelToken?.isCompleted ?? false;

  /// Request cancellation of the current upload run. Safe to call repeatedly.
  void cancelUpload() {
    final token = _uploadCancelToken;
    if (token != null && !token.isCompleted) {
      _log.log('UPLOAD CANCEL requested by user');
      token.complete();
      _haltCardCopies();
      _notify();
    }
  }

  /// Stop pressed on the progress page. While paused the run has already ended, so there is nothing to
  /// cancel: the session goes straight to the summary as a stopped run (it can still be resumed there).
  void stopUpload() {
    switch (stopActionFor(running: _uploadRunning, onProgressPage: state.step == ImportSessionStep.uploading)) {
      case StopAction.cancelRun:
        cancelUpload();
      case StopAction.finishPaused:
        _log.log('UPLOAD STOP requested by user while paused');
        state = state.copyWith(step: ImportSessionStep.complete, cancelled: true, paused: false);
      case StopAction.nothing:
        break;
    }
  }

  // ---- Split pause: the card copy and the uploads can be paused on their own ----

  /// The user paused copying from the card ([ImportSessionState.cardPaused]).
  bool _cardPaused = false;

  /// The user paused the uploads ([ImportSessionState.uploadsPaused]).
  bool _uploadsPaused = false;

  /// Per-file: completed when the user pauses uploads while this file is being worked on. Like Skip it
  /// aborts the file, but the file goes back to pending and the loop waits for Resume.
  Completer<void>? _holdToken;

  /// One token per card copy in progress. Completed when the run is cancelled or the card copy is paused,
  /// so a copy stops within a slice (its partial is kept and resumed later).
  final Set<Completer<void>> _copyTokens = {};

  void _haltCardCopies() {
    for (final t in _copyTokens) {
      if (!t.isCompleted) {
        t.complete();
      }
    }
  }

  /// A token for one card copy: already completed when the run was cancelled or the card is paused.
  Completer<void> _newCopyToken(Completer<void> cancelToken) {
    final t = Completer<void>();
    if (cancelToken.isCompleted || _cardPaused) {
      t.complete();
    }
    _copyTokens.add(t);
    return t;
  }

  /// Pauses copying from the memory card; files already in the phone cache keep uploading.
  void pauseCardCopy() {
    if (!_uploadRunning || _cardPaused) {
      return;
    }
    _cardPaused = true;
    _log.log('CARD COPY PAUSE requested by user (cached files keep uploading)');
    _haltCardCopies();
    state = state.copyWith(cardPaused: true);
  }

  void resumeCardCopy() {
    if (!_cardPaused) {
      return;
    }
    _cardPaused = false;
    _log.log('CARD COPY RESUMED by user');
    state = state.copyWith(cardPaused: false);
    final token = _uploadCancelToken;
    if (token != null && !token.isCompleted) {
      _startCacheFiller(token);
    }
  }

  /// Pauses the uploads; the memory card keeps copying into the phone cache.
  void pauseUploadsOnly() {
    if (!_uploadRunning || _uploadsPaused) {
      return;
    }
    _uploadsPaused = true;
    _log.log('UPLOADS PAUSE requested by user (card copy continues)');
    final hold = _holdToken;
    if (hold != null && !hold.isCompleted) {
      hold.complete();
    }
    state = state.copyWith(uploadsPaused: true);
    final token = _uploadCancelToken;
    if (token != null && !token.isCompleted) {
      _startCacheFiller(token);
    }
  }

  void resumeUploadsOnly() {
    if (!_uploadsPaused) {
      return;
    }
    _uploadsPaused = false;
    _log.log('UPLOADS RESUMED by user');
    state = state.copyWith(uploadsPaused: false);
  }

  /// Waits while the card copy is paused (for reads of the card such as the check before an auto-delete).
  Future<void> _waitWhileCardPaused(Completer<void> cancelToken, [Completer<void>? stop]) async {
    while (_cardPaused && !cancelToken.isCompleted && !(stop?.isCompleted ?? false)) {
      await Future<void>.delayed(const Duration(milliseconds: 500));
    }
  }

  /// batch3 item 6: pause. Halts the queue exactly like Stop (the current file
  /// returns to pending; already-sent chunks are remembered by the server, so
  /// Resume's re-handshake never re-uploads them) but the session STAYS on the
  /// progress page in a paused state instead of going to the completion screen.
  bool _pauseRequested = false;

  void pauseUpload() {
    if (_uploadRunning && !_pauseRequested) {
      _pauseRequested = true;
      _log.log('UPLOAD PAUSE requested by user');
      cancelUpload();
    }
  }

  /// batch3 item 6: skip the file the loop is CURRENTLY working on (copy, hash
  /// or transfer). It is marked `skipped` (not failed, not pending) and the
  /// queue moves straight on to the next file.
  Completer<void>? _skipToken;

  void skipCurrentFile(String localPath) {
    if (_uploadingPath == localPath && !(_skipToken?.isCompleted ?? true)) {
      _log.log('SKIP requested for ${localPath.split('/').last}');
      _skipToken!.complete();
      _notify();
    }
  }

  /// Requeues a previously-skipped file so it's picked up again. While the
  /// upload loop is still running, the dynamic queue (`startUpload`'s outer
  /// `while (true)`) re-scans for `pending` files on every iteration — the
  /// same mechanism that lets `addFolders` inject new work mid-run — so
  /// flipping the status back is enough; no restart needed. If the loop has
  /// already finished (session on the completion screen), this just leaves
  /// the file pending for the next Resume/retry.
  void retrySkippedFile(String localPath) {
    for (final s in state.uploadSets) {
      for (final f in s.files) {
        if (f.localPath == localPath && f.status == UploadFileStatus.skipped) {
          f.status = UploadFileStatus.pending;
          _log.log('-- un-skipped ${f.filename}, requeued');
          _notify();
          return;
        }
      }
    }
  }

  /// Network watchdog hooks for the file in flight (null between files).
  Future<void> Function({bool networkChanged})? _checkStall;

  final _sourceDeleter = CopypartySourceDeleter();

  /// Set when deleting originals failed (or cannot work) in this run: later files skip the attempt and
  /// keep their original, and the notice says it once instead of on every file.
  /// Cards (by [cardVolumeOf]) whose originals cannot be deleted this run, with the system's reason.
  final Map<String, String> _deleteBlockedByCard = {};

  /// Per file: how many times the network "came back" without that file making any progress, and
  /// the bytes it had then. Stops an endless stall-and-retry loop when small requests work but
  /// uploads never do (typically a VPN or link that drops large packets).
  final Map<String, ({int retries, int bytes})> _noProgressRetries = {};
  static const _maxNoProgressRetries = 3;

  /// Fires whenever the phone's network changes (Wi-Fi, mobile, VPN) during an upload session.
  StreamController<void>? _networkChanges;
  StreamSubscription<List<ConnectivityResult>>? _connectivitySub;

  Future<bool> _vpnOn() async {
    try {
      return (await Connectivity().checkConnectivity()).contains(ConnectivityResult.vpn);
    } catch (_) {
      return false;
    }
  }

  /// "Waiting for network": keeps the file pending and its staged copy cached, re-checks the server
  /// with back-off (and at once when the network changes), and tells the user what is happening.
  Future<NetworkWaitResult> _waitForNetwork(
    String hostUrl,
    String uploadPath,
    String password,
    Completer<void> cancelToken,
    UploadFailureAdvice advice,
  ) async {
    final vpn = await _vpnOn();
    final message = '${waitingForNetworkMessage(hostUrl, vpnOn: vpn)}\n${advice.detail}';
    final waiter = CopypartyNetworkWaiter(
      probe: () {
        _uploader.resetConnection(); // a fresh connection pool on the (possibly new) network
        return _uploader.preflight(hostUrl, uploadPath, password);
      },
      networkChanges: _networkChanges?.stream,
    );
    final result = await waiter.wait(
      cancelled: cancelToken.future,
      lastProblem: advice,
      onWaiting: (nextCheckAt, attempt) {
        _log.log('   waiting for network: check #${attempt + 1} at $nextCheckAt');
        state = state.copyWith(networkWaiting: true, connectionProblem: message, nextNetworkCheckAt: nextCheckAt);
      },
    );
    return result;
  }

  /// Retry ONE failed (or skipped) file. Its staged copy, if any, is reused, so a large file is
  /// not copied off the card again. Starts the upload loop when none is running.
  Future<void> retryFile(String localPath) async {
    for (final s in state.uploadSets) {
      for (final f in s.files) {
        if (f.localPath != localPath) {
          continue;
        }
        if (f.status == UploadFileStatus.skipped) {
          retrySkippedFile(localPath);
        } else if (f.status == UploadFileStatus.failed) {
          f.status = UploadFileStatus.pending;
          f.errorMessage = null;
          f.uploadedBytes = 0;
          _log.log('-- retry ${f.filename}');
          _notify();
        } else {
          return;
        }
        if (!_uploadRunning) {
          await startUpload(selectedFilePaths: {localPath});
        }
        return;
      }
    }
  }

  void reset() {
    cancelUpload();
    state = const ImportSessionState();
  }

  Future<void> scan(String directoryPath) async {
    state = state.copyWith(step: ImportSessionStep.scanning, directoryPath: directoryPath, scannedFiles: 0);

    // Backstop cleanup for staged copies orphaned by an app that was killed
    // mid-import and never resumed. Recent ones are kept so a near-term resume
    // can still reuse them without re-reading the source. (batch: item 4)
    unawaited(_staging.sweepStale(const Duration(days: 7), DateTime.now()));

    try {
      final config = _ref.read(appConfigProvider).copyparty;
      final pairer = CopypartyFilePairer(
        triggerExtensions: config.triggerExtensions,
        defaultNativeDestination: CopypartyFilePairer.parseDefaultDestination(config.defaultDestination),
      );
      final scanned = await pairer.scanDirectoryWithReport(
        directoryPath,
        onFileFound: (count) => state = state.copyWith(scannedFiles: count),
      );
      final sets = scanned.sets;
      _log.log('SCAN ${scanned.report.logLine}');
      for (final set in sets) {
        set.rootPath = directoryPath;
        for (final file in set.files) {
          file.existingReceipt = await _receiptRepo.findByLocalPath(file.localPath);
        }
      }

      // A file already copied into the cache (from before the app was closed, or
      // a prior/aborted run) is marked "Copied" so a reopened import reflects the
      // cache instead of showing 0%. (cache-detect feature)
      await _detectCachedFiles(sets);

      // FB3: do NOT block the picker on a server listing here — show the file
      // list immediately and let the options step verify status lazily.
      state = state.copyWith(
        step: ImportSessionStep.options,
        uploadSets: sets,
        totalFiles: sets.fold<int>(0, (s, u) => s + u.files.length),
        leftOutNote: scanned.report.leftOutNote,
        clearLeftOutNote: scanned.report.leftOutNote == null,
      );
    } catch (e) {
      state = state.copyWith(step: ImportSessionStep.idle, errorMessage: 'Scan failed: $e');
    }
  }

  Future<void> startUpload({Set<String>? selectedFilePaths, ResumeMode resume = ResumeMode.all}) async {
    // Never run two upload loops at once. A caller (appendSelectedSets / resume /
    // retry) that fires while a loop is still active — including during its
    // teardown await — just returns; the live loop already picks up new pending
    // files from state. Set synchronously before any await. (concurrency finding 1)
    if (_uploadRunning) {
      return;
    }
    _uploadRunning = true;

    // Reachability check first: a dead link (no Wi-Fi, VPN off) fails here in seconds with one
    // clear instruction, instead of 60 s per file. Files stay pending, so starting again resumes.
    {
      final pre = _ref.read(appConfigProvider).copyparty;
      final prePassword = await _ref.read(copypartyPasswordProvider.future);
      final problem = await _uploader.preflight(pre.hostUrl, pre.uploadPath, prePassword);
      if (problem != null && (problem.isConnectionProblem || problem.kind == UploadFailureKind.auth)) {
        _log.log('PREFLIGHT BLOCKED: ${problem.detail}');
        state = state.copyWith(connectionProblem: problem.userText);
        _uploadRunning = false;
        return;
      }
      if (state.connectionProblem != null) {
        state = state.copyWith(clearConnectionProblem: true);
      }
    }

    // A new run (Start, Resume or Retry) gives every file fresh stall retries and source checks.
    _noProgressRetries.clear();
    _sourceChecks.clear();
    _keepOriginalTokens.clear();
    _checkChain = Future<void>.value();
    _deleteBlockedByCard.clear();
    state = state.copyWith(clearNotice: true);
    // Auto-delete on: check once, up front, that this card's originals can be deleted at all, so a
    // read-only card is reported before the batch rather than on every file.
    final deleteSetting = _ref.read(appConfigProvider).copyparty.autoDeleteAfterVerify;
    final anyDeletes = state.uploadSets
        .expand((s) => s.files)
        .where((f) => selectedFilePaths == null || selectedFilePaths.contains(f.localPath))
        .any((f) => shouldAutoDelete(setting: deleteSetting, override: f.deleteOriginalOverride));
    if (anyDeletes) {
      // One check per card that has files to delete, in a folder of THAT card that exists now. (Checking only
      // the first picked folder blocked every card once that folder's card was removed.)
      final folderByCard = <String, String>{};
      for (final f in state.uploadSets.expand((s) => s.files)) {
        if (selectedFilePaths != null && !selectedFilePaths.contains(f.localPath)) {
          continue;
        }
        if (!shouldAutoDelete(setting: deleteSetting, override: f.deleteOriginalOverride)) {
          continue;
        }
        final dir = File(f.localPath).parent.path;
        final card = cardVolumeOf(f.localPath);
        if (!folderByCard.containsKey(card) && Directory(dir).existsSync()) {
          folderByCard[card] = dir;
        }
      }
      for (final e in folderByCard.entries) {
        final blocked = await _sourceDeleter.deleteBlockedReason(e.value);
        if (blocked != null && blocksWholeCard(blocked)) {
          _deleteBlockedByCard[e.key] = blocked;
          state = state.copyWith(notice: originalsKeptNotice(blocked, card: cardNameOf(e.key)));
          _log.log('AUTO-DELETE UNAVAILABLE on ${e.key}: $blocked; its originals will be kept');
        } else if (blocked != null) {
          _log.log('delete check on ${e.key} said "$blocked"; trying each file anyway');
        }
      }
    }
    // Files uploaded before a Pause or Stop whose delete was cut short: finish those deletes now, alongside the
    // remaining uploads.
    final toFinish = deletesToFinish(
      state.uploadSets.expand((s) => s.files),
      selected: selectedFilePaths,
      setting: deleteSetting,
    );
    if (toFinish.isNotEmpty) {
      _log.log('RESUME: finishing ${toFinish.length} delete(s) interrupted by Pause/Stop');
    }

    // Watch the phone's network for the whole session: a change re-checks the file in flight at
    // once, and wakes a "Waiting for network" wait early.
    _networkChanges = StreamController<void>.broadcast();
    await _connectivitySub?.cancel();
    _connectivitySub = Connectivity().onConnectivityChanged.listen((results) {
      _log.log('network changed: ${results.map((r) => r.name).join(', ')}');
      _networkChanges?.add(null);
      final check = _checkStall;
      if (check != null) {
        unawaited(check(networkChanged: true));
      }
    });

    // Keep the device awake for the whole upload. Without this, a long import
    // (multi-GB files over slow links = many minutes) gets the screen-off doze /
    // low-memory killer, and Android silently kills the in-app upload loop
    // mid-transfer — the exact "crashed, no error" the diagnostic log showed
    // (log ends mid-chunk, no Dart error). Mirrors the standard backup page.
    try {
      await WakelockPlus.enable();
    } catch (_) {}
    // A wakelock alone wasn't enough on Samsung — see CLAUDE.md. Raise this
    // process to foreground OOM-kill priority for the duration of the import.
    // Logged explicitly (crash-diagnosis gap): a prior crash log had zero
    // evidence of whether this ever engaged, since a failure here was
    // previously swallowed silently on both the Dart and Kotlin sides.
    final fgServiceStarted = await CopypartyForegroundService.start();
    _log.log('foreground service start → ${fgServiceStarted ? 'ok' : 'FAILED (import continues without it)'}');

    final config = _ref.read(appConfigProvider).copyparty;
    // Q3: folder recreation is now a persistent setting, not a per-import flag.
    final createFolders = config.recreateFolderStructure;
    // batch item 4: copy each file to local phone storage before hashing/upload.
    final useStaging = config.stageToLocalBeforeUpload;
    final password = await _ref.read(copypartyPasswordProvider.future);
    final packageInfo = await PackageInfo.fromPlatform();

    // Log the EXACT config this run will use so the diagnostic log proves
    // whether settings (e.g. upload path) were picked up or stale-cached.
    _log.section('IMPORT SESSION  app v${packageInfo.version}');
    _log.log('config.hostUrl       = "${config.hostUrl}"');
    _log.log('config.uploadPath    = "${config.uploadPath}"');
    _log.log('config.parallelConns = ${config.parallelConnections}');
    _log.log('config.selfSigned    = ${config.allowSelfSignedCert}');
    _log.log('config.stageToLocal  = ${config.stageToLocalBeforeUpload}');
    _log.log('config.cacheSizeMb   = ${config.cacheSizeMb}');
    _log.log('config.sortSmallest  = ${config.sortSmallestFirst}');
    _log.log('config.autoDelete    = ${config.autoDeleteAfterVerify}');
    _log.log('password set         = ${password.isNotEmpty}');
    _log.log('files selected       = ${selectedFilePaths?.length ?? state.totalFiles}');

    final effectiveTotal = selectedFilePaths != null ? selectedFilePaths.length : state.totalFiles;

    final cancelToken = _uploadCancelToken = Completer<void>();
    final startPauses = pausesForResume(resume, useCache: useStaging);
    if (resume != ResumeMode.all) {
      _log.log(
        'RESUME ${resume.name}: card copy ${startPauses.cardPaused ? 'paused' : 'on'}, '
        'uploads ${startPauses.uploadsPaused ? 'paused' : 'on'}',
      );
    }

    state = state.copyWith(
      step: ImportSessionStep.uploading,
      completedFiles: 0,
      totalFiles: effectiveTotal,
      selectedPaths: selectedFilePaths,
      cancelled: false,
      paused: false,
      cardPaused: startPauses.cardPaused,
      uploadsPaused: startPauses.uploadsPaused,
    );
    _pauseRequested = false;
    _cardPaused = startPauses.cardPaused;
    _uploadsPaused = startPauses.uploadsPaused;
    for (final f in toFinish) {
      final id = f.deleteInterruptedReceiptId;
      if (id != null) {
        _deleteInBackground(f, id, fromCache: f.deleteInterruptedFromCache, cancelToken: cancelToken);
      }
    }
    // Seed the cache indicator with whatever is already on disk (e.g. resuming
    // a paused/interrupted run) so the progress page doesn't open at a stale 0%.
    if (useStaging) {
      await _refreshCacheUsage();
    }
    _heartbeatTimer?.cancel();
    _heartbeatTimer = Timer.periodic(const Duration(seconds: 30), (_) => _logMemory('heartbeat'));

    // Single persistent listener on the SESSION-long cancelToken.future, rather
    // than one per file: a per-file `.then()` registration on this same
    // long-lived Future would accumulate one closure per file for the entire
    // session (never released until cancel/crash) — real growth on a
    // thousand-file import, the exact kind of pressure behind the earlier OOM
    // crashes. `_currentFileToken` is repointed each iteration; this one
    // subscription completes whichever file's token is current. (batch3 item 6)
    Completer<void>? currentFileToken;
    unawaited(
      cancelToken.future.then((_) {
        final t = currentFileToken;
        if (t != null && !t.isCompleted) {
          t.complete();
        }
      }),
    );

    // Dynamic queue loop: on each iteration pick the next SELECTED + PENDING
    // file from the LIVE state, so folders added mid-run via addFolders() are
    // picked up. When "upload smallest first" is on we take the pending file
    // from the smallest group. (item 2 + item 4)
    bool cancelled = false;
    try {
      while (true) {
        if (cancelToken.isCompleted) {
          cancelled = true;
          break;
        }
        if (_uploadsPaused) {
          // Uploads paused by the user: nothing is sent, but the card keeps copying into the cache.
          _uploadingPath = null;
          if (useStaging) {
            _startCacheFiller(cancelToken);
          }
          await Future<void>.delayed(const Duration(milliseconds: 500));
          continue;
        }
        final sel = state.selectedPaths;
        final candidates = <({UploadSet set, UploadFile file})>[];
        for (final s in state.uploadSets) {
          for (final f in s.files) {
            if (sel != null && !sel.contains(f.localPath)) {
              continue;
            }
            if (f.status != UploadFileStatus.pending) {
              continue;
            }
            candidates.add((set: s, file: f));
          }
        }
        if (candidates.isEmpty) {
          break;
        }
        if (_cardPaused && useStaging) {
          // Card copy paused by the user: only files already in the phone cache can go; wait when none are.
          final now = uploadableNow(candidates, cardPaused: true, useCache: true, isCached: (c) => c.file.stagedReady);
          candidates
            ..clear()
            ..addAll(now);
          if (candidates.isEmpty) {
            _uploadingPath = null;
            await Future<void>.delayed(const Duration(milliseconds: 500));
            continue;
          }
        }
        // Prefer an ALREADY-STAGED candidate for the loop's next pick,
        // regardless of size order — it can start uploading (network) RIGHT
        // NOW while any other pending candidate is still being copied to the
        // phone (USB/disk) by the read-ahead filler in the background.
        // Without this, a smaller-but-not-yet-staged file could win the
        // size-order pick and leave an already-fully-cached file sitting idle
        // — network unused — until its own copy finishes. Decorate-sort
        // (index kept as the final tiebreaker) since List.sort isn't stable
        // and the natural scan order matters when sortSmallestFirst is off.
        final decorated = [for (var i = 0; i < candidates.length; i++) (i: i, c: candidates[i])];
        decorated.sort((a, b) {
          final aStaged = a.c.file.stagedReady ? 0 : 1;
          final bStaged = b.c.file.stagedReady ? 0 : 1;
          if (aStaged != bStaged) {
            return aStaged.compareTo(bStaged);
          }
          if (config.sortSmallestFirst) {
            final sizeCmp = a.c.set.totalBytes.compareTo(b.c.set.totalBytes);
            if (sizeCmp != 0) {
              return sizeCmp;
            }
          }
          return a.i.compareTo(b.i);
        });
        final set = decorated.first.c.set;
        final file = decorated.first.c.file;
        // Mark it as the loop's current file so the read-ahead filler excludes
        // it (concurrency finding 2).
        _uploadingPath = file.localPath;
        _rememberXmp(file);
        _logMemory('start ${file.filename}');
        // batch3 item 6: per-file token that fires on session-cancel OR skip.
        // The network/hash calls for THIS file abort on it; the catch below
        // tells the two apart (skip → mark skipped + continue; cancel → break).
        final skip = _skipToken = Completer<void>();
        final hold = _holdToken = Completer<void>();
        final fileToken = Completer<void>();
        currentFileToken = fileToken;
        void completeFileToken(void _) {
          if (!fileToken.isCompleted) {
            fileToken.complete();
          }
        }

        unawaited(skip.future.then(completeFileToken));
        unawaited(hold.future.then(completeFileToken));
        // Network watchdog for THIS file: if bytes stop moving and a quick probe says the server is
        // gone (or the phone's network changes and the probe fails), abort the in-flight request so
        // the loop can wait for the network and resume, instead of sitting on a 60-120 s timeout.
        final netAbort = Completer<UploadFailureAdvice>();
        unawaited(netAbort.future.then(completeFileToken));
        var lastBytes = file.uploadedBytes;
        var lastProgressAt = DateTime.now();
        var checking = false;
        Future<void> checkStall({bool networkChanged = false}) async {
          if (checking || netAbort.isCompleted || fileToken.isCompleted) {
            return;
          }
          if (file.uploadedBytes != lastBytes) {
            lastBytes = file.uploadedBytes;
            lastProgressAt = DateTime.now();
            if (!networkChanged) {
              return;
            }
          }
          final transferring = file.status == UploadFileStatus.uploading || file.status == UploadFileStatus.handshaking;
          if (!transferring) {
            return;
          }
          final since = DateTime.now().difference(lastProgressAt);
          if (!networkChanged && since < CopypartyStallWatch.checkEvery) {
            return;
          }
          checking = true;
          try {
            final probe = await _uploader.preflight(config.hostUrl, config.uploadPath, password);
            if (CopypartyStallWatch.shouldAbort(sinceProgress: since, probe: probe) && !netAbort.isCompleted) {
              _log.log('-- NETWORK STALL on ${file.filename} after ${since.inSeconds}s: ${probe!.detail}');
              netAbort.complete(probe);
            }
          } finally {
            checking = false;
          }
        }

        _checkStall = checkStall;
        final stallTimer = Timer.periodic(CopypartyStallWatch.checkEvery, (_) => unawaited(checkStall()));
        {
          // FB9: when "create folders" is on, mirror the file's subfolder beneath
          // the upload path, rooted at the set's OWN picked folder (so added
          // folders mirror correctly, not against the first pick's root).
          final uploadPath =
              file.uploadPathOverride ??
              (createFolders
                  ? mirroredUploadPath(config.uploadPath, set.rootPath ?? state.directoryPath, file.localPath)
                  : config.uploadPath);
          int? receiptId;
          // Stage the file to local phone storage first (copy + hash in one USB
          // read pass) when enabled — then upload from the fast local copy. Null
          // means "read directly from the source" (staging off, or it failed /
          // ran out of space → automatic fallback). (batch: item 4)
          HashedFile? staged;
          try {
            if (useStaging && (file.needsCopyparty || file.needsImmich)) {
              // Race the (possibly long) card copy against skip so Skip works
              // during the copy phase too. On skip the underlying copy carries
              // on in the background exactly like a filler prefetch — its result
              // stays in the cache for a later retry. (batch3 item 6)
              staged = await Future.any<HashedFile?>([
                _acquireStaged(file, cancelToken),
                skip.future.then<HashedFile?>((_) => null),
                hold.future.then<HashedFile?>((_) => null),
              ]);
              if ((skip.isCompleted || hold.isCompleted) && !cancelToken.isCompleted) {
                throw const CopypartyCancelledException();
              }
              if (staged == null && _cardPaused && !cancelToken.isCompleted) {
                // The card copy was paused while this file was being copied: it stays pending (the partial
                // copy is kept) and never falls back to reading the card directly.
                file.staging = false;
                _log.log('-- CARD PAUSED during copy of ${file.filename}: left pending');
                _notify();
                continue;
              }
            }
            // Copy phase is over for THIS file — clear the flags so the card
            // stops showing "Copying"/"Copied" regardless of which backend runs next.
            file.staging = false;
            file.stagedReady = false;
            // A fresh copy just landed on disk — publish the new cache total right
            // away rather than waiting for the read-ahead filler's next tick.
            if (staged != null) {
              await _refreshCacheUsage();
            }

            // Card removed? A file with a complete staged copy continues from the
            // phone; a file WITHOUT one fails fast with a clear message instead of
            // letting a dead-mount read throw deep inside the upload pipeline —
            // and the loop moves on to the remaining (staged) files. (unmount bug)
            if (staged == null) {
              var sourceAvailable = false;
              try {
                sourceAvailable = File(file.localPath).existsSync();
              } catch (_) {}
              if (!sourceAvailable) {
                file.status = UploadFileStatus.failed;
                file.errorMessage = 'Source unavailable (memory card removed?) — reconnect the card and retry';
                _log.log('!! SOURCE GONE ${file.filename}: no staged copy, skipping');
                _notify();
                continue;
              }
            }
            final readPath = staged?.path ?? file.localPath;

            // Auto-delete needs a second, independent read of the ORIGINAL to catch a bad first read
            // (the staged copy, its hash and the server would all agree on corrupt bytes). Start it now,
            // in parallel with this file's upload: the card is much faster than the network, so it is
            // normally finished before the upload is, and the delete then waits for nothing.
            final deleteOriginal = shouldAutoDelete(
              setting: config.autoDeleteAfterVerify,
              override: file.deleteOriginalOverride,
            );
            if (staged != null && deleteOriginal) {
              _startSourceCheck(file, cancelToken);
            }

            // Keep the read-ahead cache filler running so the following files
            // copy from the card into the cache (up to the cache budget) while
            // this one uploads over the network. (cache-size feature)
            if (useStaging) {
              _startCacheFiller(cancelToken);
            }

            // ---- Copyparty upload ----
            if (file.needsCopyparty) {
              file.staging = false;
              // A staged file is already hashed → it's now handshaking, not
              // hashing; reset the bar so it doesn't flash "hashing 100%".
              file.status = staged != null ? UploadFileStatus.handshaking : UploadFileStatus.hashing;
              file.uploadedBytes = 0;
              _notify();

              void onUp(int bytesDone, int bytesTotal) {
                // POSTing chunks to copyparty — flip to `uploading` so the phase
                // chip changes to "Copyparty". The bar fills 0→100% over upload.
                // bytesDone/bytesTotal are already absolute bytes across the
                // WHOLE file (uploadHashedFile folds in the already-confirmed
                // baseline for a resume), so no fraction math needed here —
                // doing it here previously scaled "fraction of NEEDED chunks
                // done" against the full file size, which made a mostly-done
                // resume look like it was racing from 0% to 100% on just the
                // handful of remaining chunks instead of reflecting reality.
                file.status = UploadFileStatus.uploading;
                file.transferStartMs ??= DateTime.now().millisecondsSinceEpoch;
                file.uploadedBytes = bytesDone;
                _notify();
              }

              final HashedFile hashed;
              final HandshakeResult confirmed;
              final bool alreadyOnServer;
              if (staged != null) {
                // Already hashed during staging — go straight to handshake/upload.
                hashed = staged;
                final (res, already) = await _uploader.uploadHashedFile(
                  staged,
                  config.hostUrl,
                  uploadPath,
                  password,
                  parallelism: config.parallelConnections,
                  onUploadProgress: onUp,
                  cancelToken: fileToken,
                );
                confirmed = res;
                alreadyOnServer = already;
              } else if (file.cachedHash != null) {
                // Resuming a paused/cancelled attempt that read directly from
                // the source (staging off, or unavailable for this file) —
                // already hashed once this session, so reuse it instead of a
                // full USB re-read + re-hash pass (many minutes for a
                // multi-GB file) on every resume. (pause/resume fix)
                hashed = file.cachedHash!;
                final (res, already) = await _uploader.uploadHashedFile(
                  hashed,
                  config.hostUrl,
                  uploadPath,
                  password,
                  parallelism: config.parallelConnections,
                  onUploadProgress: onUp,
                  cancelToken: fileToken,
                );
                confirmed = res;
                alreadyOnServer = already;
              } else {
                // Direct-from-source path: hash + upload in one call as before.
                final (h, res, already) = await _uploader.uploadFile(
                  readPath,
                  config.hostUrl,
                  uploadPath,
                  password,
                  parallelism: config.parallelConnections,
                  onHashProgress: (done, total) {
                    file.status = UploadFileStatus.hashing;
                    file.uploadedBytes = done;
                    _notify();
                  },
                  onUploadProgress: onUp,
                  cancelToken: fileToken,
                );
                hashed = h;
                confirmed = res;
                alreadyOnServer = already;
              }
              // Remember it for a possible future pause/resume this session
              // (harmless to set even for the staged/cache-hit branches above).
              file.cachedHash = hashed;

              file.sha512 = hashed.fileHash;
              file.wark = confirmed.wark;
              file.uploadedBytes = file.sizeBytes;
              file.alreadyOnServer = alreadyOnServer;
              file.status = UploadFileStatus.confirmed;

              // Record the ACTUAL folder this file went to (mirrored sub-path
              // under FB9) so the completion-screen delete re-verifies the right
              // location, not the flat base path. (Review BLOCKER 1)
              final uploadFolderUrl = '${config.hostUrl.trimRight()}/${_stripSlashes(uploadPath)}';
              file.uploadFolderUrl = uploadFolderUrl;

              // Write DB receipt — upload_confirmed=true since uploadFile() only
              // returns successfully after the confirmation handshake passes.
              final uploadUrl = '$uploadFolderUrl/${file.filename}';
              receiptId = await _receiptRepo.insert(
                CopypartyReceipt(
                  filename: file.filename,
                  localPath: file.localPath,
                  sizeBytes: file.sizeBytes,
                  sha512File: hashed.fileHash,
                  wark: confirmed.wark,
                  uploadTimestamp: DateTime.now().toUtc(),
                  copypartyUrl: uploadUrl,
                  uploadConfirmed: true,
                  // Saved so a later verify needs no re-read of the card (trusted once a second read matched).
                  chunkHashes: hashed.chunkHashes,
                  chunkSizeBytes: hashed.chunkSizeBytes,
                  sha1Base64: hashed.sha1Base64,
                  sourceMtimeMs: _cardMtimeMs(file),
                ),
              );
              file.dbRecordWritten = true;
              // A new file just became eligible for Pending Cleanup — without
              // this the settings badge (a plain, non-reactive FutureProvider)
              // only ever refreshed itself when the cleanup page invalidated
              // it after a delete, so it kept showing whatever count was
              // cached from BEFORE this import's uploads completed. (fixes:
              // "Free up space" badge stuck on a stale, too-low count)
              _ref.invalidate(pendingCleanupProvider);
              // Re-upload of a tracked file: the fresh receipt supersedes the
              // old row so Pending Cleanup doesn't show duplicates. (item 18)
              final oldReceiptId = file.existingReceipt?.id;
              if (oldReceiptId != null && oldReceiptId != receiptId) {
                try {
                  await _receiptRepo.markSourceDeleted(oldReceiptId);
                } catch (_) {}
              }

              // FB11: the .cpreceipt sidecar file is redundant now that presence
              // is verified live against the server; we no longer write it. The
              // DB receipt (above) remains — Pending Cleanup needs it.
            }

            // ---- Immich native upload ----
            if (file.needsImmich) {
              file.status = UploadFileStatus.immichUploading;
              file.uploadedBytes = 0;
              file.transferStartMs ??= DateTime.now().millisecondsSinceEpoch;
              _notify();

              final result = await _uploadToImmich(file, fileToken, staged?.path);
              if (result.isSuccess) {
                file.immichAssetId = result.remoteAssetId;
                if (receiptId != null && result.remoteAssetId != null) {
                  await _receiptRepo.markImmichUploaded(receiptId, result.remoteAssetId!);
                }
                unawaited(_stackRawWithJpg(set));
              } else if (result.isCancelled || fileToken.isCompleted) {
                // Cancelled during the Immich upload → stop like a copyparty cancel.
                throw const CopypartyCancelledException();
              } else {
                throw Exception(result.errorMessage ?? 'Immich upload failed');
              }
            }

            // Auto-delete after BOTH backends are done (item 5): safeToDelete
            // already requires the Immich asset id for Immich-native files, so a
            // "both"/Immich file is only removed once it's confirmed in Immich —
            // not just on copyparty. Runs for copyparty-only files too.
            if (deleteOriginal && file.safeToDelete && receiptId != null) {
              final pendingCheck = staged != null ? _sourceChecks[file.localPath] : null;
              if (staged != null && (pendingCheck == null || !pendingCheck.done)) {
                // The check re-reads the original from the (slow) card. Don't hold the queue for it: the next
                // files upload while it finishes, and the original is deleted then (or kept, with the reason).
                _log.log('SOURCE ${file.filename}: check continues in the background; queue moves on');
                _deleteInBackground(file, receiptId, fromCache: true, cancelToken: cancelToken);
              } else {
                await _finishSourceDelete(
                  file: file,
                  receiptId: receiptId,
                  fromCache: staged != null,
                  cancelToken: cancelToken,
                  giveUp: fileToken.future,
                  inline: true,
                );
              }
            }

            // Freeze the transfer duration so "total · elapsed · avg" is stable in
            // the UI (a file that never transferred — already on server — keeps
            // both timestamps null and shows no timing). (batch: item 2)
            if (file.transferStartMs != null && !file.alreadyOnServer) {
              file.transferEndMs = DateTime.now().millisecondsSinceEpoch;
            }
            file.status = UploadFileStatus.receiptWritten;
            // Fully confirmed on all needed backends → the local staged copy has
            // done its job; reclaim the space. (Only on SUCCESS — an interrupted
            // upload keeps its staged copy so it can resume without re-reading
            // the source.) (batch: item 4)
            if (staged != null) {
              await _staging.discard(file.localPath);
              file.stagedReady = false;
              // Reflect the drop immediately — the read-ahead filler (below) only
              // republishes cacheUsedBytes when it finds another file to stage, so
              // near the end of an import (nothing left to prefetch) this is the
              // only place the indicator would otherwise update.
              await _refreshCacheUsage();
              // Space freed → let the read-ahead filler resume if it had paused
              // because the cache was full. (cache-size feature)
              if (useStaging) {
                _startCacheFiller(cancelToken);
              }
            }
            state = state.copyWith(completedFiles: state.completedFiles + 1);
          } catch (e) {
            // Check skip/cancel FIRST, regardless of what exception actually
            // surfaced — not just for CopypartyCancelledException. Skip/cancel
            // abort the in-flight request by racing it against a token via
            // Future.any and closing the connection; depending on exactly
            // which future in that race resolves first, the abort can surface
            // as our own CopypartyCancelledException OR as the raw underlying
            // SocketException/ClientException from the connection actually
            // breaking. Gating only on the former meant a skip that happened
            // to lose that race showed up as a hard FAILED card with a raw
            // exception message instead of a clean skip. (fixes: skip mid-chunk
            // showing as failed)
            if (!cancelToken.isCompleted && skip.isCompleted) {
              // SKIP (batch3 item 6): mark this file skipped — not failed, not
              // pending — and move straight on to the next file. Any staged copy
              // stays cached for a later retry.
              file.staging = false;
              file.status = UploadFileStatus.skipped;
              file.uploadedBytes = 0;
              _log.log('-- SKIPPED ${file.filename}');
              _notify();
              continue;
            }
            if (!cancelToken.isCompleted && hold.isCompleted) {
              // Uploads paused by the user: back to pending (the server keeps the chunks it has and the
              // cached copy stays), and the loop waits at the top until Resume.
              file.staging = false;
              file.status = UploadFileStatus.pending;
              _log.log('-- UPLOADS PAUSED at ${file.filename}: left pending');
              _notify();
              continue;
            }
            if (cancelToken.isCompleted) {
              // User cancelled (pause/stop) mid-file: leave it pending (not
              // failed) so it can be resumed cleanly next run, and stop the
              // loop. The staged copy (if any) is intentionally KEPT for a
              // fast resume. uploadedBytes is deliberately NOT reset here —
              // it's the real number of bytes the server already has (up2k
              // resume skips already-uploaded chunks via the handshake), so
              // zeroing it made a paused file look like it had lost all
              // progress when nothing was actually discarded. The next
              // upload attempt for this file resets it properly once a fresh
              // handshake determines the real (possibly non-zero) starting
              // point.
              file.staging = false;
              file.status = UploadFileStatus.pending;
              cancelled = true;
              _log.log('-- CANCELLED at ${file.filename}');
              _notify();
              break;
            }
            // Neither skip nor cancel was requested. A network abort from the watchdog, or any
            // failure that means the link is gone, does NOT fail the file: it waits for the network
            // and resumes (up2k resumes from the chunks the server is still missing). Anything else
            // fails the file with what the user must do plus a detail line for the server logs.
            final advice = netAbort.isCompleted
                ? await netAbort.future
                : UploadFailureAdvice.classify(e, hostUrl: config.hostUrl, uploadPath: config.uploadPath);
            file.staging = false;
            if (!advice.isConnectionProblem) {
              file.status = UploadFileStatus.failed;
              file.errorMessage = advice.userText;
              _log.log('!! FAILED ${file.filename}: $e  [${advice.detail}]');
              _notify();
              continue;
            }
            file.status = UploadFileStatus.pending;
            file.errorMessage = null;
            _log.log('-- WAITING FOR NETWORK at ${file.filename}: $e  [${advice.detail}]');
            final waitResult = await _waitForNetwork(config.hostUrl, config.uploadPath, password, cancelToken, advice);
            switch (waitResult.outcome) {
              case NetworkWaitOutcome.recovered:
                final prev = _noProgressRetries[file.localPath];
                final retries = prev != null && file.uploadedBytes <= prev.bytes ? prev.retries + 1 : 1;
                _noProgressRetries[file.localPath] = (retries: retries, bytes: file.uploadedBytes);
                if (retries <= _maxNoProgressRetries) {
                  _log.log('-- NETWORK BACK, resuming ${file.filename} (try $retries)');
                  state = state.copyWith(clearConnectionProblem: true);
                  continue;
                }
                // The server answers small checks but this file keeps stalling with no progress.
                _noProgressRetries.remove(file.localPath);
                file.status = UploadFileStatus.failed;
                const action =
                    'The server answers, but this upload keeps stalling. This usually means the VPN or '
                    'network drops large transfers: turn the VPN off (or allow local network access) and '
                    'stay on home Wi-Fi, then tap Retry.';
                file.errorMessage = '$action\n${advice.detail}';
                _log.log('-- NEEDS ATTENTION at ${file.filename}: stalled $retries times with no progress');
                state = state.copyWith(
                  networkWaiting: false,
                  connectionProblem: 'Needs attention. $action\n${advice.detail}',
                );
                cancelled = true;
                _notify();
              case NetworkWaitOutcome.cancelled:
                state = state.copyWith(clearConnectionProblem: true);
                cancelled = true;
                _log.log('-- CANCELLED while waiting for network at ${file.filename}');
                _notify();
              case NetworkWaitOutcome.gaveUp:
              case NetworkWaitOutcome.blocked:
                final last = waitResult.advice ?? advice;
                file.status = UploadFileStatus.failed;
                file.errorMessage = last.userText;
                _log.log('-- NEEDS ATTENTION at ${file.filename}: ${last.detail}');
                state = state.copyWith(
                  networkWaiting: false,
                  connectionProblem: 'Needs attention. ${last.action}\n${last.detail}',
                );
                cancelled = true;
                _notify();
            }
            break;
          } finally {
            stallTimer.cancel();
            _checkStall = null;
          }
        }
      }
    } catch (e, st) {
      // Any error that escapes the per-file handler (candidate selection,
      // discard, a notify, an unexpected state error) would otherwise vanish
      // with the app. Log it AND force it to disk so a crash leaves a trace.
      _log.log('!!!! UPLOAD LOOP CRASHED: $e\n$st');
      cancelled = true;
      // Complete the token so the read-ahead filler and every in-flight copy
      // (which loop on `!cancelToken.isCompleted`) stop promptly — otherwise
      // teardown would block draining the whole cache and a filler could outlive
      // this dead loop into the next resume. (concurrency finding 1)
      if (!cancelToken.isCompleted) {
        cancelToken.complete();
      }
      _haltCardCopies();
      try {
        await _log.flush();
      } catch (_) {}
    } finally {
      // Teardown ALWAYS runs (even on an unexpected throw) so _uploadRunning and
      // the cancel token can't get stuck true → a wedged, unrestartable session.
      // Because _uploadRunning gated entry, this invocation is the sole owner of
      // the shared state here; no second loop can have started. (concurrency finding 1)
      //
      // Settle the read-ahead cache filler and every in-flight card copy before
      // returning. On cancel each copy holds the now-completed token, aborts
      // within a chunk and self-deletes its partial, so awaiting them guarantees
      // no detached writer survives into a later resume. (review finding 2)
      // Checks of originals that ran on in the background: finish them (and their deletes) before the run ends,
      // still under the wakelock and foreground service. Stop/Pause end them at once (originals kept).
      if (_pendingSourceDeletes.isNotEmpty) {
        _log.log('finishing ${_pendingSourceDeletes.length} background check(s) of originals before the run ends');
        for (final d in List<Future<void>>.of(_pendingSourceDeletes)) {
          try {
            await d;
          } catch (_) {}
        }
      }
      final filler = _cacheFillFuture;
      if (filler != null) {
        try {
          await filler;
        } catch (_) {}
      }
      for (final copy in List<Future<HashedFile?>>.of(_inFlightStaging.values)) {
        try {
          await copy;
        } catch (_) {}
      }
      _heartbeatTimer?.cancel();
      _heartbeatTimer = null;
      await _connectivitySub?.cancel();
      _connectivitySub = null;
      await _networkChanges?.close();
      _networkChanges = null;
      if (state.networkWaiting) {
        state = state.copyWith(networkWaiting: false);
      }
      _uploadCancelToken = null;
      _uploadRunning = false;
      _uploadingPath = null;
      _skipToken = null;
      _holdToken = null;
      _cardPaused = false;
      _uploadsPaused = false;
      if (state.cardPaused || state.uploadsPaused) {
        state = state.copyWith(cardPaused: false, uploadsPaused: false);
      }
      final wasPaused = _pauseRequested;
      _pauseRequested = false;
      try {
        await WakelockPlus.disable();
      } catch (_) {}
      final fgServiceStopped = await CopypartyForegroundService.stop();
      _log.log(
        'foreground service stop → ${fgServiceStopped ? 'ok' : 'failed (harmless — process is exiting FG mode anyway)'}',
      );
      _log.log(
        'IMPORT SESSION ${wasPaused ? 'paused' : (cancelled ? 'cancelled' : 'complete')}: '
        '${state.completedFiles}/${state.totalFiles} files done',
      );
      // Only advance to the completion screen if we're still uploading — a
      // concurrent reset() (e.g. the user left the page) must not be clobbered.
      if (state.step == ImportSessionStep.uploading) {
        if (wasPaused) {
          // batch3 item 6: PAUSE keeps the session on the progress page with a
          // Resume control instead of jumping to the completion screen.
          state = state.copyWith(paused: true);
        } else {
          state = state.copyWith(step: ImportSessionStep.complete, cancelled: cancelled);
        }
      }
    }
  }

  /// Checks the original against the upload and deletes it, without holding the queue. Tracked in
  /// [_pendingSourceDeletes], which the run's end waits for (under the wakelock and foreground service).
  void _deleteInBackground(
    UploadFile file,
    int receiptId, {
    required bool fromCache,
    required Completer<void> cancelToken,
  }) {
    final keep = _keepOriginalToken(file.localPath);
    file.sourceCheckPending = true;
    file.sourceNote = 'Uploaded. The original is deleted once it has been checked against the upload.';
    late final Future<void> pending;
    pending =
        _finishSourceDelete(
              file: file,
              receiptId: receiptId,
              fromCache: fromCache,
              cancelToken: cancelToken,
              giveUp: Future.any<void>([keep.future, cancelToken.future]),
              inline: false,
            )
            .catchError((Object e) {
              file.sourceNote = 'Original kept on the card: the check before deleting failed ($e).';
            })
            .whenComplete(() {
              file.sourceCheckPending = false;
              _keepOriginalTokens.remove(file.localPath);
              _pendingSourceDeletes.remove(pending);
              _notify();
            });
    _pendingSourceDeletes.add(pending);
  }

  /// Sets already stacked in Immich this session (by set id), so a stack is made once.
  final Set<String> _stackedSets = {};

  /// Stacks a RAW photo with the JPG/HEIC the camera saved next to it, JPG as the cover, once every one of them
  /// is in Immich (setting "Stack RAW with its JPG", on by default). Best effort: a failure is only logged.
  Future<void> _stackRawWithJpg(UploadSet set) async {
    if (!_ref.read(appConfigProvider).copyparty.stackRawJpg || _stackedSets.contains(set.id)) {
      return;
    }
    final ids = rawJpgStack([
      for (final f in set.files) (filename: f.filename, assetId: f.immichAssetId ?? f.existingReceipt?.immichAssetId),
    ]);
    if (ids == null) {
      return;
    }
    _stackedSets.add(set.id);
    try {
      await _ref.read(apiServiceProvider).stacksApi.createStack(StackCreateDto(assetIds: ids));
      _log.log('STACKED in Immich: ${set.files.map((f) => f.filename).join(' + ')} (cover ${ids.first})');
    } catch (e) {
      _stackedSets.remove(set.id);
      _log.log('could not stack ${set.files.map((f) => f.filename).join(' + ')} in Immich: $e');
    }
  }

  /// Logs the app's resident memory (RSS). A silent crash that also kills other
  /// apps (e.g. the VPN) is a system-wide OOM; this shows whether OUR process is
  /// the one growing (a leak) or staying flat (pressure from elsewhere / disk
  /// dirty pages). Cheap — safe to call per file. (crash instrumentation)
  void _logMemory(String tag) {
    try {
      final rssMib = (ProcessInfo.currentRss / (1024 * 1024)).round();
      final cacheMib = _lastCacheBytes ~/ (1024 * 1024);
      _log.log('MEM $tag  rss=${rssMib}MiB  cacheOnDisk≈${cacheMib}MiB');
    } catch (_) {}
  }

  int _lastCacheBytes = 0;

  /// Re-sums the actual on-disk staging cache and publishes it to
  /// `state.cacheUsedBytes` (progress-page indicator) and `_lastCacheBytes`
  /// (memory diagnostic log) in one place, so both stay in sync with the
  /// single source of truth instead of drifting apart.
  Future<int> _refreshCacheUsage() async {
    final used = await _staging.currentCacheBytes();
    _lastCacheBytes = used;
    state = state.copyWith(cacheUsedBytes: used);
    return used;
  }

  /// Returns a local staged [HashedFile] for [file], or null to upload directly
  /// from the source (staging off / failed / out of space → fallback). Shares
  /// the in-flight-staging dedup so if the read-ahead filler is already copying
  /// this file, the loop awaits the SAME copy instead of starting a second one.
  ///
  /// Never budget-gated: this is the loop's OWN current file — it must be
  /// staged regardless of cache fullness, or the upload can't proceed at all.
  Future<HashedFile?> _acquireStaged(UploadFile file, Completer<void> cancelToken) {
    return _ensureStaged(file, cancelToken, enforceBudget: false);
  }

  /// Copies [file] into the cache exactly once: if a copy for this source path
  /// is already in flight (started by the loop or the filler) return that same
  /// future; otherwise start one. The actual copy runs under [_stageLock] so
  /// only one card read happens at a time.
  ///
  /// [enforceBudget] is true only for the read-ahead filler's speculative
  /// prefetch (see _fillCache) — a candidate it picks may no longer fit by the
  /// time its turn on the card lock arrives (see _copyFromCardLocked).
  Future<HashedFile?> _ensureStaged(UploadFile file, Completer<void> cancelToken, {required bool enforceBudget}) {
    final existing = _inFlightStaging[file.localPath];
    if (existing != null) {
      return existing;
    }
    final fut = _doStageLocked(file, cancelToken, enforceBudget: enforceBudget);
    _inFlightStaging[file.localPath] = fut;
    unawaited(
      fut.whenComplete(() {
        if (identical(_inFlightStaging[file.localPath], fut)) {
          _inFlightStaging.remove(file.localPath)?.ignore();
        }
      }),
    );
    return fut;
  }

  Future<HashedFile?> _doStageLocked(
    UploadFile file,
    Completer<void> cancelToken, {
    required bool enforceBudget,
  }) async {
    if (cancelToken.isCompleted) {
      return null;
    }
    // FAST PATH — reuse an existing valid cache copy WITHOUT taking the card
    // lock. Reading the marker is a quick local check that never touches the
    // card, so an already-staged file uploads immediately instead of queueing
    // behind the read-ahead filler's in-flight copy. (fixes "uploads waiting for
    // a copy to complete" — the card lock previously serialised even cache hits.)
    try {
      final existing = await _staging.findValidStaged(file.localPath);
      if (existing != null) {
        file.staging = false;
        file.stagedReady = true;
        _notify();
        return existing;
      }
    } catch (_) {}
    if (cancelToken.isCompleted) {
      return null;
    }
    // SLOW PATH — an actual card read. Serialise it behind any other in-flight
    // copy so only ONE card read happens at a time (the card is serial).
    return _copyFromCardLocked(file, cancelToken, enforceBudget: enforceBudget);
  }

  Future<HashedFile?> _copyFromCardLocked(UploadFile file, Completer<void> cancelToken, {required bool enforceBudget}) {
    final prev = _stageLock;
    final done = Completer<void>();
    _stageLock = done.future;
    return () async {
      if (prev != null) {
        try {
          await prev;
        } catch (_) {}
      }
      Completer<void>? copyToken;
      try {
        if (cancelToken.isCompleted) {
          return null;
        }
        // Re-validate the budget HERE, at the exact moment the real card read
        // is about to start — not back when _fillCache first picked this
        // candidate. This candidate may have sat queued behind _stageLock
        // while another copy (e.g. the main loop's own current file, which is
        // never budget-gated) ran to completion and grew the cache past the
        // point where this one still fits — the upfront check in _fillCache
        // is a cheap early-exit, not the authority. Nothing else writes to the
        // cache concurrently (only one holder of _stageLock at a time), so a
        // pass here holds for this copy's entire duration. (cache-overshoot fix)
        if (enforceBudget) {
          final config = _ref.read(appConfigProvider).copyparty;
          final budget = config.cacheSizeMb * 1024 * 1024;
          final used = await _staging.currentCacheBytes();
          if (used > 0 && used + file.sizeBytes > budget) {
            _log.log(
              'staging: skipping read-ahead for ${file.filename} — would exceed the '
              '${(config.cacheSizeMb / 1024).round()} GiB cache budget '
              '(used≈${used ~/ (1024 * 1024)}MiB, file=${file.sizeBytes ~/ (1024 * 1024)}MiB)',
            );
            return null;
          }
        }
        if (_cardPaused) {
          return null;
        }
        file.stageStartMs ??= DateTime.now().millisecondsSinceEpoch;
        copyToken = _newCopyToken(cancelToken);
        final hashed = await _staging.stage(
          file.localPath,
          cancelToken: copyToken,
          uploadPath: file.uploadPathOverride,
          onProgress: (bytesCopied, total, verifying) {
            // Drive the card's "Copying to phone N%" WITHOUT changing status —
            // the file must stay `pending` so the upload loop still picks it.
            file.staging = true;
            file.stagedReady = false;
            file.uploadedBytes = bytesCopied;
            // A resumed partial gets RE-HASHED (verified) from byte 0 up to the
            // resume point before any new copying happens — same numerator
            // climbing from 0 as a real copy, so without this flag it reads as
            // "the copy restarted from scratch" even though no data was lost
            // (confirmed via a diagnostic log: a paused 6880MiB partial showed
            // "608 MiB" moments after resuming — that was verify progress, not
            // a fresh copy).
            file.verifyingResume = verifying;
            _notify();
          },
        );
        file.verifyingResume = false;
        // Copy AND hash are done (hashing happens during the copy) → "Copied".
        file.staging = false;
        file.stagedReady = true;
        file.stageEndMs = DateTime.now().millisecondsSinceEpoch;
        // A later retry succeeded (e.g. space freed up) — this file no longer
        // needs the card, so drop it from the "still needs the card" warning.
        file.stagingFallback = false;
        file.stagingFallbackReason = null;
        _notify();
        return hashed;
      } on CopypartyCancelledException {
        file.staging = false;
        file.stagedReady = false;
        file.verifyingResume = false;
        // Leave uploadedBytes as-is: the partial copy on disk is preserved
        // (staging.service no longer deletes it) and stageAndHash resumes
        // from it next time, so the displayed progress should reflect that
        // rather than jumping back to 0 while paused.
        // Clear so a later retry's timing starts fresh instead of including
        // this aborted attempt's dead time.
        file.stageStartMs = null;
        _notify();
        return null;
      } catch (e) {
        // Out of space / IO error → fall back to reading direct from the card.
        // Loud, not just a log line: without this the user has no way to know
        // a file they assumed was safely cached still needs the card
        // connected until it finishes (observed: phone ran out of storage
        // mid-import, several files silently needed the card again, and the
        // user reasonably unmounted it believing everything was staged).
        _log.log('staging failed for ${file.filename}: $e — reading direct from source');
        file.staging = false;
        file.stagedReady = false;
        file.uploadedBytes = 0;
        file.stageStartMs = null;
        file.stagingFallback = true;
        file.stagingFallbackReason = '$e';
        file.verifyingResume = false;
        _notify();
        return null;
      } finally {
        if (copyToken != null) {
          _copyTokens.remove(copyToken);
        }
        done.complete();
        if (identical(_stageLock, done.future)) {
          _stageLock = null;
        }
      }
    }();
  }

  /// Starts the read-ahead cache filler if it isn't already running. The filler
  /// copies pending files into the cache ahead of the upload loop, in upload
  /// order, until the cache budget (config.cacheSizeMb) is full or nothing is
  /// left to stage — then it exits and is restarted after a discard frees space.
  /// (cache-size feature)
  void _startCacheFiller(Completer<void> cancelToken) {
    if (_cacheFillFuture != null || _cardPaused) {
      return;
    }
    if (!_ref.read(appConfigProvider).copyparty.stageToLocalBeforeUpload) {
      return;
    }
    _cacheFillFuture = _fillCache(cancelToken).whenComplete(() => _cacheFillFuture = null);
  }

  Future<void> _fillCache(Completer<void> cancelToken) async {
    while (!cancelToken.isCompleted && !_cardPaused) {
      final config = _ref.read(appConfigProvider).copyparty;
      if (!config.stageToLocalBeforeUpload) {
        return;
      }
      final budget = config.cacheSizeMb * 1024 * 1024;
      final sel = state.selectedPaths;

      // Pick the next file to read ahead, in upload order (smallest-first
      // honoured), skipping ones already staged/in-flight and the file the
      // upload loop is currently handling (concurrency finding 2).
      final candidates = <UploadFile>[];
      final owner = <UploadFile, UploadSet>{};
      for (final s in state.uploadSets) {
        for (final f in s.files) {
          if (f.status != UploadFileStatus.pending || f.stagedReady) {
            continue;
          }
          if (f.localPath == _uploadingPath || _inFlightStaging.containsKey(f.localPath)) {
            continue;
          }
          if (sel != null && !sel.contains(f.localPath)) {
            continue;
          }
          candidates.add(f);
          owner[f] = s;
        }
      }
      if (candidates.isEmpty) {
        return;
      }
      if (config.sortSmallestFirst) {
        candidates.sort((a, b) => owner[a]!.totalBytes.compareTo(owner[b]!.totalBytes));
      }

      // Budget against the ACTUAL bytes on disk (data-integrity + concurrency
      // finding 3): the in-memory stagedReady tally under-counted the file
      // currently uploading (its copy is still on disk) and in-flight partials,
      // letting the cache overshoot the cap. currentCacheBytes() sums the real
      // staging dir. Always allow at least one file (used==0) so a single file
      // bigger than the whole cache still stages one-at-a-time; otherwise stop
      // and wait for an upload to discard and free space (which restarts us).
      final used = await _refreshCacheUsage();
      if (cancelToken.isCompleted) {
        return;
      }
      // Find the FIRST candidate (in the order above) that fits, rather than
      // only ever checking candidates.first — a single large file earlier in
      // that order (e.g. next-in-upload-order when sortSmallestFirst is off)
      // used to make the whole filler give up permanently even though a
      // smaller file further down would easily fit in the remaining headroom.
      // (observed: cache sat flat for 20+ minutes with several GiB of unused
      // budget while a large in-progress file blocked every other candidate)
      UploadFile? next;
      for (final c in candidates) {
        if (used == 0 || used + c.sizeBytes <= budget) {
          next = c;
          break;
        }
      }
      if (next == null) {
        // Every remaining candidate is too big for the current headroom —
        // genuinely nothing to do until an upload finishes and discards.
        return;
      }
      final result = await _ensureStaged(next, cancelToken, enforceBudget: true);
      // A staging failure (out of space / IO) or a budget re-check that failed
      // once this candidate reached the front of the card queue both resolve to
      // null — stop filling so we don't spin in a tight fail loop; the loop
      // will fall back per-file, and a later discard restarts the filler.
      if (result == null && !next.stagedReady) {
        return;
      }
    }
  }

  /// Live name/size verification for [sets] against their target server folders
  /// (same listing logic as the options step, minus the heavy Immich-by-checksum
  /// pass). Used by the add-folders selection page and after appending sets so
  /// their group summaries resolve instead of sitting on "checking server…"
  /// forever. Safe to call fire-and-forget; failures leave states unknown.
  /// (batch3 item 13)
  Future<void> verifySetsAgainstServer(List<UploadSet> sets) async {
    try {
      final config = _ref.read(appConfigProvider).copyparty;
      final uploader = _ref.read(copypartyUploaderProvider);
      String password = '';
      try {
        password = await _ref.read(copypartyPasswordProvider.future);
      } catch (_) {}
      final listings = <String, Map<String, int>>{};
      for (final set in sets) {
        for (final file in set.files) {
          final folder =
              file.uploadPathOverride ??
              (config.recreateFolderStructure
                  ? mirroredUploadPath(config.uploadPath, set.rootPath ?? state.directoryPath, file.localPath)
                  : config.uploadPath);
          if (!listings.containsKey(folder)) {
            try {
              listings[folder] = await uploader.listUploadFolder(config.hostUrl, folder, password);
            } on CopypartyUploadException {
              // Folder doesn't exist yet on the server → nothing uploaded there.
              listings[folder] = const <String, int>{};
            }
          }
          file.verification = CopypartyUploaderService.verificationFromListing(
            listings[folder] ?? const {},
            file.filename,
            file.sizeBytes,
            immichApplicable: CopypartyFilePairer.isNativeImmichFilename(file.filename),
          );
        }
      }
      _notify();
    } catch (e) {
      // Genuine connection failure — leave verification unknown; the UI shows
      // the unresolved state rather than a stale/false "checking…".
      _log.log('verifySetsAgainstServer failed: $e');
      _notify();
    }
  }

  /// Marks files that already have a valid cache copy as "Copied" so a reopened
  /// import reflects the cache instead of showing 0%. (cache-detect feature)
  Future<void> _detectCachedFiles(List<UploadSet> sets) async {
    for (final set in sets) {
      for (final file in set.files) {
        try {
          final existing = await _staging.findValidStaged(file.localPath);
          if (existing != null) {
            file.stagedReady = true;
            file.uploadedBytes = file.sizeBytes;
          }
        } catch (_) {}
      }
    }
  }

  /// Resume a stopped run (item 3): re-runs the upload loop for the files still
  /// pending in the current selection (already-done files are skipped).
  Future<void> resumeUpload({ResumeMode mode = ResumeMode.all}) async {
    await startUpload(selectedFilePaths: state.selectedPaths, resume: mode);
  }

  /// Scan folders WITHOUT touching the live session (item 4): returns the found
  /// upload sets (rootPath set, receipts loaded) so a selection page can let the
  /// user pick before anything is appended to the ongoing task.
  Future<List<UploadSet>> scanFolders(List<String> directoryPaths) async =>
      (await scanFoldersWithReport(directoryPaths)).sets;

  /// [scanFolders] plus why an empty result is empty (shown to the user and logged).
  Future<({List<UploadSet> sets, List<FolderScanReport> reports})> scanFoldersWithReport(
    List<String> directoryPaths,
  ) async {
    final reports = <FolderScanReport>[];
    final config = _ref.read(appConfigProvider).copyparty;
    final pairer = CopypartyFilePairer(
      triggerExtensions: config.triggerExtensions,
      defaultNativeDestination: CopypartyFilePairer.parseDefaultDestination(config.defaultDestination),
    );
    final newSets = <UploadSet>[];
    // De-dup against files already queued so re-picking a folder can't double it.
    final existing = state.uploadSets.expand((s) => s.files).map((f) => f.localPath).toSet();
    for (final dir in directoryPaths) {
      final scanned = await pairer.scanDirectoryWithReport(dir);
      final sets = scanned.sets;
      var queued = 0;
      for (final set in sets) {
        set.rootPath = dir;
        final before = set.files.length;
        set.files.removeWhere((f) => existing.contains(f.localPath));
        queued += before - set.files.length;
        for (final file in set.files) {
          file.existingReceipt = await _receiptRepo.findByLocalPath(file.localPath);
        }
      }
      final report = scanned.report.withAlreadyQueued(queued);
      _log.log('ADD FOLDERS ${report.logLine}');
      reports.add(report);
      newSets.addAll(sets.where((s) => s.files.isNotEmpty));
    }
    return (sets: newSets, reports: reports);
  }

  /// Append user-selected files from already-scanned sets to the live queue and
  /// selection (item 4). Only [selectedPaths] are marked for upload; unselected
  /// files still show in the group but stay out of the selection. If no upload
  /// is currently running, kicks one off for the merged selection.
  Future<void> appendSelectedSets(List<UploadSet> newSets, Set<String> selectedPaths) async {
    // Keep only sets that contributed at least one selected file, so the queue
    // isn't cluttered with fully-deselected groups.
    final keptSets = newSets.where((s) => s.files.any((f) => selectedPaths.contains(f.localPath))).toList();
    final addedPaths = keptSets.expand((s) => s.files).map((f) => f.localPath).where(selectedPaths.contains).toSet();
    if (addedPaths.isEmpty) {
      return;
    }

    _log.log('ADD FOLDERS: +${keptSets.length} set(s), +${addedPaths.length} selected file(s)');
    // Reflect any already-cached copies among the added files as "Copied".
    await _detectCachedFiles(keptSets);
    // Resolve the appended groups' server status in the background so their
    // summaries don't sit on "checking server…" forever. (batch3 item 13)
    unawaited(verifySetsAgainstServer(keptSets));
    state = state.copyWith(
      uploadSets: [...state.uploadSets, ...keptSets],
      selectedPaths: {...?state.selectedPaths, ...addedPaths},
      totalFiles: state.totalFiles + addedPaths.length,
    );
    _notify();

    // If a loop is already running it will pick up the newly-appended pending
    // files from state on its next iteration; otherwise kick one off for the
    // merged selection. Gated on _uploadRunning (not the cancel-token state) so
    // it can't spawn a second loop during a teardown window. (concurrency finding 1)
    if (!_uploadRunning) {
      await startUpload(selectedFilePaths: state.selectedPaths);
    } else {
      // Loop already running — nudge the read-ahead filler in case it had exited
      // (cache full / nothing left) before these files were added. (cache-size)
      final token = _uploadCancelToken;
      if (token != null && !token.isCompleted) {
        _startCacheFiller(token);
      }
    }
  }

  /// batch3 item 20: queue files straight from the phone cache into the live
  /// upload (or start one). Sets are built from the cache markers' metadata, so
  /// this works even when the original card is no longer attached — the bytes
  /// come from the cache; the receipt still records the ORIGINAL source path.
  Future<void> queueCachedFiles(List<StagedCacheEntry> entries) async {
    final existing = state.uploadSets.expand((s) => s.files).map((f) => f.localPath).toSet();
    final config = _ref.read(appConfigProvider).copyparty;
    final defaultDest = CopypartyFilePairer.parseDefaultDestination(config.defaultDestination);
    final newSets = <UploadSet>[];
    final paths = <String>{};
    final toPlan = <UploadSet>[];
    final cachedCopy = <String, String>{};
    for (final e in entries) {
      if (existing.contains(e.sourcePath)) {
        continue;
      }
      final native = CopypartyFilePairer.isNativeImmichFilename(e.filename);
      final parent = e.sourcePath.substring(0, e.sourcePath.lastIndexOf('/') < 0 ? 0 : e.sourcePath.lastIndexOf('/'));
      final file = UploadFile(
        localPath: e.sourcePath,
        filename: e.filename,
        sizeBytes: e.sizeBytes,
        lastModifiedMs: e.modified.millisecondsSinceEpoch,
        isNativeImmichFile: native,
        destination: native ? defaultDest : UploadDestination.copypartyOnly,
      );
      file.existingReceipt = await _receiptRepo.findByLocalPath(e.sourcePath);
      // Same folder as before: where it was already uploaded, else the one chosen when it was cached. Without
      // this a cached file went to the plain upload folder, not its automatic folder.
      file.uploadPathOverride = cachedFileFolder(
        receiptUrl: file.existingReceipt?.copypartyUrl,
        cachedUploadPath: e.uploadPath,
      );
      final set = UploadSet(files: [file], directoryPath: parent, rootPath: parent);
      newSets.add(set);
      paths.add(e.sourcePath);
      if (file.uploadPathOverride == null) {
        toPlan.add(set);
        cachedCopy[e.sourcePath] = e.stagedPath;
      }
    }
    if (paths.isEmpty) {
      return;
    }
    if (toPlan.isNotEmpty && config.autoFolders) {
      // Copies cached by older builds have no folder recorded: plan them like a new import, reading the
      // camera details from the cached copy when the card is not attached.
      try {
        final plan = await _ref
            .read(autoFolderServiceProvider)
            .readingFrom((p) => File(p).existsSync() ? p : (cachedCopy[p] ?? p))
            .plan(toPlan);
        for (final set in toPlan) {
          final name = plan.folderBySet[set.id];
          if (name != null) {
            for (final f in set.files) {
              f.uploadPathOverride = autoFolderUploadPath(config.uploadPath, name);
            }
          }
        }
      } catch (e) {
        _log.log('QUEUE FROM CACHE: automatic folders failed ($e); using the upload folder');
      }
    }
    _log.log(
      'QUEUE FROM CACHE: +${paths.length} file(s) → '
      '${newSets.map((s) => s.files.first.uploadPathOverride ?? config.uploadPath).toSet().join(', ')}',
    );
    await appendSelectedSets(newSets, paths);
  }

  /// batch3 item 18: queue receipt re-uploads (cleanup "Upload now") into the
  /// live import so they show on the active-uploads pages, preserving each
  /// receipt's ORIGINAL server folder via uploadPathOverride (review L1).
  Future<void> queueReceiptUploads(List<CopypartyReceipt> receipts) async {
    final existing = state.uploadSets.expand((s) => s.files).map((f) => f.localPath).toSet();
    final newSets = <UploadSet>[];
    final paths = <String>{};
    for (final r in receipts) {
      if (existing.contains(r.localPath)) {
        continue;
      }
      String uploadPath;
      try {
        final uri = Uri.parse(r.copypartyUrl);
        final segs = List<String>.from(uri.pathSegments)..removeWhere((seg) => seg.isEmpty);
        if (segs.isNotEmpty) {
          segs.removeLast(); // drop the filename
        }
        uploadPath = '/${segs.join('/')}';
      } catch (_) {
        uploadPath = _ref.read(appConfigProvider).copyparty.uploadPath;
      }
      final native = CopypartyFilePairer.isNativeImmichFilename(r.filename);
      final parent = r.localPath.substring(0, r.localPath.lastIndexOf('/') < 0 ? 0 : r.localPath.lastIndexOf('/'));
      final file = UploadFile(
        localPath: r.localPath,
        filename: r.filename,
        sizeBytes: r.sizeBytes,
        lastModifiedMs: r.uploadTimestamp.millisecondsSinceEpoch,
        isNativeImmichFile: native,
        destination: native ? UploadDestination.both : UploadDestination.copypartyOnly,
      );
      file.uploadPathOverride = uploadPath;
      file.existingReceipt = r;
      newSets.add(UploadSet(files: [file], directoryPath: parent, rootPath: parent));
      paths.add(r.localPath);
    }
    if (paths.isEmpty) {
      return;
    }
    _log.log('QUEUE RECEIPT RE-UPLOAD: +${paths.length} file(s)');
    await appendSelectedSets(newSets, paths);
  }

  /// Retry just the files that failed in the last run (item 3): reset them to
  /// pending and re-run the normal upload loop for only those files.
  Future<void> retryFailed() async {
    final failedPaths = <String>{};
    for (final set in state.uploadSets) {
      for (final file in set.files) {
        if (file.status == UploadFileStatus.failed) {
          file.status = UploadFileStatus.pending;
          file.errorMessage = null;
          file.uploadedBytes = 0;
          failedPaths.add(file.localPath);
        }
      }
    }
    if (failedPaths.isEmpty) {
      return;
    }
    await startUpload(selectedFilePaths: failedPaths);
  }

  /// Diagnostic self-test: uploads each selected file under several controlled
  /// variations so the cause of upload failures can be isolated from hard data
  /// instead of theory. Variations per file:
  ///   • orig       — original name + content (baseline)
  ///   • rename     — new name, SAME content  (does the wark change?)
  ///   • newcontent — new name + appended bytes → a brand-new wark the server
  ///                  has never seen (the real test of "a fresh upload works")
  ///   • newfolder  — new content into a fresh subfolder
  /// Everything is written to the diagnostic log; results are returned for UI.
  Future<List<UploadAttemptResult>> runSelfTest(List<String> filePaths) async {
    final config = _ref.read(appConfigProvider).copyparty;
    final password = await _ref.read(copypartyPasswordProvider.future);
    final packageInfo = await PackageInfo.fromPlatform();
    final stamp = DateTime.now().millisecondsSinceEpoch;

    _log.section('SELF-TEST SUITE  app v${packageInfo.version}');
    _log.log(
      'host=${config.hostUrl}  uploadPath=${config.uploadPath}  '
      'files=${filePaths.length}  stamp=$stamp',
    );

    final tmp = await getTemporaryDirectory();
    final results = <UploadAttemptResult>[];

    Future<void> attempt(String path, String uploadPath, String label, {bool sequential = false}) async {
      results.add(
        await _uploader.runInstrumentedUpload(
          filePath: path,
          hostUrl: config.hostUrl,
          uploadPath: uploadPath,
          password: password,
          label: label,
          parallelism: config.parallelConnections,
          sequential: sequential,
        ),
      );
    }

    for (final path in filePaths) {
      final base = path.split('/').last;
      final dot = base.lastIndexOf('.');
      final stem = dot > 0 ? base.substring(0, dot) : base;
      final ext = dot > 0 ? base.substring(dot) : '';
      // Prefer a staged copy for every read below — content-equivalent to the
      // card, faster, and doesn't require the card to still be inserted.
      // (staged-preference sweep)
      final effectivePath = (await _staging.findValidStaged(path))?.path ?? path;

      // 1. baseline — original name + content
      await attempt(effectivePath, config.uploadPath, 'orig:$base');

      // 2. renamed copy, SAME bytes
      File? renamed;
      try {
        renamed = await File(effectivePath).copy('${tmp.path}/${stem}__rn$stamp$ext');
        await attempt(renamed.path, config.uploadPath, 'rename:$base');
      } catch (e) {
        _log.log('rename variation setup failed: $e');
      }

      // 3 & 4. new name + appended bytes → brand-new wark (parallel upload)
      File? newc;
      try {
        newc = await File(effectivePath).copy('${tmp.path}/${stem}__nc$stamp$ext');
        await newc.writeAsBytes(utf8.encode('\n#immich-selftest-$stamp\n'), mode: FileMode.append);
        await attempt(newc.path, config.uploadPath, 'newcontent:$base');
        await attempt(newc.path, '${config.uploadPath}/selftest_$stamp', 'newfolder:$base');
      } catch (e) {
        _log.log('newcontent variation setup failed: $e');
      }

      // 5. fresh wark uploaded SEQUENTIALLY in-order (parallelism=1). Head-to-head
      // with the parallel #3 above: if this PASSES where parallel FAILS, the
      // server mis-places concurrent/out-of-order chunks.
      File? seqc;
      try {
        seqc = await File(effectivePath).copy('${tmp.path}/${stem}__sq$stamp$ext');
        await seqc.writeAsBytes(utf8.encode('\n#immich-selftest-SEQ-$stamp\n'), mode: FileMode.append);
        await attempt(seqc.path, config.uploadPath, 'seq-newcontent:$base', sequential: true);
      } catch (e) {
        _log.log('sequential variation setup failed: $e');
      }

      try {
        await renamed?.delete();
      } catch (_) {}
      try {
        await newc?.delete();
      } catch (_) {}
      try {
        await seqc?.delete();
      } catch (_) {}
    }

    _log.section('SELF-TEST SUMMARY');
    for (final r in results) {
      _log.log(r.summaryLine);
    }
    return results;
  }

  /// Verification self-test: runs the FULL live verification (name/size/partial
  /// from `?ls`, content hash via handshake, Immich by checksum) for each file
  /// and logs a clear pass/fail summary. Lets the cleanup/verification logic be
  /// validated empirically in one shot instead of round-tripping. Returns the
  /// human-readable summary lines.
  Future<List<String>> runVerificationSelfTest(List<String> filePaths) async {
    final config = _ref.read(appConfigProvider).copyparty;
    final password = await _ref.read(copypartyPasswordProvider.future);
    final api = _ref.read(apiServiceProvider).assetsApi;
    final now = DateTime.now();

    _log.section('VERIFICATION SELF-TEST  (${filePaths.length} files)');
    final lines = <String>[];
    Map<String, int> sizes;
    try {
      sizes = await _uploader.listUploadFolder(config.hostUrl, config.uploadPath, password);
    } catch (e) {
      _log.log('listing failed: $e');
      sizes = {};
    }

    for (final path in filePaths) {
      final name = path.split('/').last;
      final fileUrl = '${config.hostUrl.trimRight()}/${_stripSlashes(config.uploadPath)}/$name';
      try {
        // Mirror production: prefer a staged copy when one exists, so this
        // self-test actually validates the code path _confirmDelete/_verifyFile
        // run, not a stale one that always reads the card. (staged-preference sweep)
        final effectivePath = (await _staging.findValidStaged(path))?.path ?? path;
        final size = await File(effectivePath).length();
        var v = CopypartyUploaderService.verificationFromListing(sizes, name, size);
        v = await _uploader.verifyHash(fileUrl: fileUrl, localPath: effectivePath, password: password, base: v);
        final applicable = CopypartyFilePairer.isNativeImmichFilename(name);
        VerifyState immich = VerifyState.unknown;
        if (applicable) {
          try {
            immich = (await immichAssetIdByChecksum(api, effectivePath)) != null ? VerifyState.yes : VerifyState.no;
          } catch (_) {}
        }
        v = v.copyWith(immich: immich, immichApplicable: applicable);
        final line =
            '$name → name=${v.filenamePresent.name} '
            'size=${v.sizeMatches.name} partial=${v.partialExists.name} '
            'hash=${v.hashFreshAt(now) ? "ok" : "no"} immich=${immich.name} '
            'SAFE=${v.safeToDeleteAt(now)}';
        _log.log(line);
        lines.add(line);
      } catch (e) {
        final line = '$name → ERROR: $e';
        _log.log(line);
        lines.add(line);
      }
    }
    _log.section('VERIFICATION SELF-TEST done');
    return lines;
  }

  /// Streams the whole-file SHA-512 of [path] (hex) — used to cross-check a
  /// staged upload against the source before an irreversible auto-delete.
  /// Independent re-reads of originals for auto-delete, per file, for the current run. Reused when an
  /// upload is interrupted and resumes, so the card is not read a third time.
  final Map<String, _SourceCheck> _sourceChecks = {};

  /// Checks of originals still running in the background (the queue moved on); awaited before the run ends.
  final List<Future<void>> _pendingSourceDeletes = [];

  /// Per file: "keep the original" — stops its check and keeps it (it stays in Pending Cleanup).
  final Map<String, Completer<void>> _keepOriginalTokens = {};

  /// One card read at a time for the checks: several at once, next to the caching read, slow every one of them.
  Future<void> _checkChain = Future<void>.value();

  Completer<void> _keepOriginalToken(String localPath) => _keepOriginalTokens.putIfAbsent(localPath, Completer.new);

  /// The user chose to skip the check before deleting [localPath]: the original is kept.
  void keepOriginal(String localPath) {
    final t = _keepOriginalTokens[localPath];
    if (t != null && !t.isCompleted) {
      _log.log('KEEP ORIGINAL requested for ${localPath.split('/').last}: check stopped, original kept');
      t.complete();
      _notify();
    }
  }

  /// Checks the original against the upload (an independent re-read for a staged upload) and deletes it.
  /// [inline]: the loop waits (the check is done, or the upload was read straight from the card); otherwise it
  /// runs in the background while the next files upload. [giveUp] = skip / keep original / stop.
  Future<void> _finishSourceDelete({
    required UploadFile file,
    required int receiptId,
    required bool fromCache,
    required Completer<void> cancelToken,
    required Future<void> giveUp,
    required bool inline,
  }) async {
    // When we uploaded from a STAGED copy the source was read only once,
    // so a transient read corruption would be self-consistent (its hash
    // matches the corrupt bytes the server accepted). Before the
    // IRREVERSIBLE source delete, re-read the source once and confirm it
    // still matches what we uploaded. This restores the cross-check the
    // direct (double-read) path gets for free. (data-integrity finding 2)
    var safeToRemove = true;
    file.deleteInterruptedReceiptId = null;
    if (fromCache) {
      // Once staged, nothing else in the pipeline needs the ORIGINAL
      // source again — this re-hash is the one exception, and only to
      // sanity-check before an irreversible delete. Check existence
      // first rather than going straight to a full streamed read: a
      // source that's gone (card removed/unmounted) should be a quick,
      // ordinary "can't verify, keep it" — not a full-file read
      // against a torn-down mount, which is exactly the kind of
      // access this project has previously seen cause USB-unmount
      // crashes (see CLAUDE.md). No delete is safe without a source
      // to compare against anyway.
      bool sourceStillThere;
      try {
        sourceStillThere = File(file.localPath).existsSync();
      } catch (_) {
        sourceStillThere = false;
      }
      if (!sourceStillThere) {
        safeToRemove = false;
        file.sourceNote = 'Original kept: it could not be found on the card to check against the upload.';
        _log.log('AUTO-DELETE SKIPPED for ${file.filename}: source gone — nothing to verify against');
      } else {
        try {
          // Normally already finished (it ran alongside the upload). If not, show it with
          // progress instead of a card that looks done at 100%.
          final check = _startSourceCheck(file, cancelToken);
          Timer? ticker;
          if (!check.done) {
            // Inline (the loop waits) it is the file's status; in the background the card shows it on its own line.
            if (inline) {
              file.status = UploadFileStatus.verifyingSource;
              file.uploadedBytes = check.bytes;
            }
            file.sourceCheckBytes = check.bytes;
            _notify();
            ticker = Timer.periodic(const Duration(milliseconds: 500), (_) {
              if (inline) {
                file.uploadedBytes = check.bytes;
              }
              file.sourceCheckBytes = check.bytes;
              _notify();
            });
          }
          final String srcHash;
          try {
            // Skip / Keep original / Stop abandons the wait (and the delete), never the safety rule.
            srcHash = await Future.any<String>([
              check.hash,
              giveUp.then<String>((_) => throw const CopypartyCancelledException()),
            ]);
          } finally {
            ticker?.cancel();
          }
          if (inline) {
            file.uploadedBytes = file.sizeBytes;
          }
          safeToRemove = srcHash == file.sha512;
          final uploadedHashes = file.cachedHash;
          if (safeToRemove && uploadedHashes != null) {
            // The independent read matched: the saved hashes now stand for the card file too.
            try {
              await _receiptRepo.saveCheckedHashes(
                receiptId,
                chunkHashes: uploadedHashes.chunkHashes,
                chunkSizeBytes: uploadedHashes.chunkSizeBytes,
                sha1Base64: uploadedHashes.sha1Base64,
                sourceMtimeMs: _cardMtimeMs(file),
              );
            } catch (_) {}
          }
          if (!safeToRemove) {
            file.sourceNote =
                'Original kept on the card: it does not match what was uploaded (possible bad read). '
                'The upload itself is complete.';
            _log.log(
              'AUTO-DELETE BLOCKED for ${file.filename}: source hash != uploaded hash '
              '(possible bad read) — keeping the source file',
            );
          }
        } on CopypartyCancelledException {
          // Stopped during the check: never delete without a finished check.
          safeToRemove = false;
          if (cancelToken.isCompleted && !(_keepOriginalTokens[file.localPath]?.isCompleted ?? false)) {
            // Pause or Stop, not "keep original": Resume finishes this delete.
            file.deleteInterruptedReceiptId = receiptId;
            file.deleteInterruptedFromCache = fromCache;
            file.sourceNote =
                'Uploaded. The original is still on the card: the check before deleting it was '
                'paused, and Resume finishes it.';
          } else {
            file.sourceNote = 'Original kept on the card: the check before deleting was stopped.';
          }
        } catch (_) {
          // Source unreadable (e.g. card pulled mid-check) → never delete.
          safeToRemove = false;
          file.sourceNote = 'Original kept on the card: it could not be read to check it.';
        }
      }
    }
    final card = cardVolumeOf(file.localPath);
    final cardBlocked = _deleteBlockedByCard[card];
    if (safeToRemove && cardBlocked != null) {
      file.sourceNote = 'Original kept on the card: ${DeleteFailureExplanation.of(cardBlocked).cause}';
    } else if (safeToRemove) {
      final deleted = await _sourceDeleter.delete(file.localPath);
      if (deleted.ok) {
        file.sourceNote = fromCache
            ? 'Original deleted from the card (checked: it matched the upload).'
            : 'Original deleted from the card.';
        try {
          await _receiptRepo.markSourceDeleted(receiptId);
        } catch (_) {}
        // This file just left Pending Cleanup (auto-deleted) — keep
        // the badge count in sync the same way a fresh receipt does.
        _ref.invalidate(pendingCleanupProvider);
      } else {
        final reason = deleted.reason ?? 'unknown';
        file.sourceNote = 'Original kept on the card: ${DeleteFailureExplanation.of(reason).cause}';
        _log.log('AUTO-DELETE FAILED for ${file.localPath}: $reason');
        if (blocksWholeCard(reason)) {
          // Nothing on this card can be deleted: say it once, keep this card's other originals, stop trying there.
          _deleteBlockedByCard[card] = reason;
          state = state.copyWith(notice: originalsKeptNotice(reason, card: cardNameOf(card)));
        }
      }
    }
    _log.log('SOURCE ${file.filename}: ${file.sourceNote}');
  }

  /// The card file's modification time now (as saved with its hashes), else the one seen at scan time.
  static int _cardMtimeMs(UploadFile file) {
    try {
      final st = FileStat.statSync(file.localPath);
      if (st.type != FileSystemEntityType.notFound) {
        return st.modified.millisecondsSinceEpoch;
      }
    } catch (_) {}
    return file.lastModifiedMs;
  }

  _SourceCheck _startSourceCheck(UploadFile file, Completer<void> cancelToken) {
    return _sourceChecks.putIfAbsent(file.localPath, () {
      final check = _SourceCheck();
      final keep = _keepOriginalToken(file.localPath);
      check.hash = _checkChain.then((_) async {
        // A paused card copy holds this read of the card too.
        await _waitWhileCardPaused(cancelToken, keep);
        _log.log('source check reading: ${file.filename}');
        return _wholeFileSha512(
          file.localPath,
          onProgress: (done) => check.bytes = done,
          cancelToken: cancelToken,
          stop: keep,
        );
      });
      _checkChain = check.hash.then((_) {}, onError: (_) {});
      unawaited(
        check.hash.then(
          (_) {
            check.done = true;
            _log.log('source check done: ${file.filename}');
          },
          onError: (Object e) {
            check.done = true;
            _log.log('source check failed: ${file.filename}: $e');
          },
        ),
      );
      _log.log('source check queued: ${file.filename}');
      return check;
    });
  }

  Future<String> _wholeFileSha512(
    String path, {
    void Function(int bytesRead)? onProgress,
    Completer<void>? cancelToken,
    Completer<void>? stop,
  }) async {
    // A card read that stops answering gives up after a minute, so it cannot hold every later check.
    return sha512OfStream(
      File(path).openRead(),
      onProgress: onProgress,
      stopped: () => (cancelToken?.isCompleted ?? false) || (stop?.isCompleted ?? false),
    );
  }

  Future<UploadResult> _uploadToImmich(UploadFile file, [Completer<void>? cancelToken, String? overridePath]) async {
    // Read the BYTES from the local staged copy when we have one (batch item 4);
    // identity fields (deviceAssetId, filename) stay the ORIGINAL so Immich
    // dedups correctly regardless of where the bytes were read from.
    final f = File(overridePath ?? file.localPath);
    final sidecar = await _xmpSidecarBytes(file);
    final fields = {
      'deviceAssetId': file.localPath,
      'deviceId': Store.get(StoreKey.deviceId),
      'fileCreatedAt': DateTime.fromMillisecondsSinceEpoch(file.lastModifiedMs).toUtc().toIso8601String(),
      'fileModifiedAt': DateTime.fromMillisecondsSinceEpoch(file.lastModifiedMs).toUtc().toIso8601String(),
      'isFavorite': 'false',
      'duration': '0',
    };
    return _immichUploadRepo.uploadFile(
      file: f,
      originalFileName: file.filename,
      fields: fields,
      cancelToken: cancelToken,
      onProgress: (bytes, total) {
        if (total > 0) {
          file.uploadedBytes = bytes;
          _notify();
        }
      },
      logContext: 'copypartyImport[${file.filename}]',
      sidecarXmp: sidecar,
    );
  }

  /// XMP sidecars seen this run (small), so one can still go to Immich with its photo after the sidecar itself
  /// was uploaded and auto-deleted from the card.
  final Map<String, List<int>> _xmpCache = {};
  static const _maxXmpBytes = 4 * 1024 * 1024;

  /// Reads an XMP sidecar into [_xmpCache] if it is one (before it can be auto-deleted).
  void _rememberXmp(UploadFile file) {
    if (!file.filename.toLowerCase().endsWith('.xmp') || file.sizeBytes > _maxXmpBytes) {
      return;
    }
    try {
      _xmpCache[file.localPath] = File(file.localPath).readAsBytesSync();
    } catch (_) {}
  }

  /// The camera's XMP sidecar for [media] (same name, in its group), for Immich: rating, title, description,
  /// keywords, GPS and date travel with the photo. Null when there is none or it cannot be read.
  Future<List<int>?> _xmpSidecarBytes(UploadFile media) async {
    for (final set in state.uploadSets) {
      if (!set.files.contains(media)) {
        continue;
      }
      final xmp = CopypartyFilePairer.xmpSidecarFor(set.files, media);
      if (xmp == null) {
        return null;
      }
      var bytes = _xmpCache[xmp.localPath];
      if (bytes == null && xmp.sizeBytes <= _maxXmpBytes) {
        try {
          bytes = await File(xmp.localPath).readAsBytes();
        } catch (_) {}
      }
      _log.log(
        bytes == null
            ? 'IMMICH ${media.filename}: sidecar ${xmp.filename} could not be read; uploading without it'
            : 'IMMICH ${media.filename}: with sidecar ${xmp.filename}',
      );
      return bytes;
    }
    return null;
  }

  // Progress callbacks (chunk upload, hashing, staging) can call _notify()
  // many times a second per file, times however many run in parallel. Every
  // call forces the whole progress screen to rebuild (it watches the full
  // session, and re-sorts/re-folds the entire file list on each build) — at
  // that rate the rebuild work itself became a second source of jank on top
  // of hashing. None of it loses data: file fields are mutated on the same
  // long-lived UploadFile objects _notify() doesn't touch, it only decides how
  // often to force a rebuild — so coalescing calls within a short window is
  // safe. Leading+trailing: the first tick in a burst publishes immediately
  // (a status change still feels instant), later ticks in the same window
  // just mark "something changed"; one final publish at the end of the
  // window guarantees the latest state (e.g. 100%, a status flip) is never
  // dropped. (jank fix — see also the compacted chunk logging below)
  Timer? _notifyThrottle;
  bool _notifyCoalesced = false;
  static const _notifyThrottleWindow = Duration(milliseconds: 120);

  void _notify() {
    if (_notifyThrottle != null) {
      _notifyCoalesced = true;
      return;
    }
    _publishNotify();
    _notifyThrottle = Timer(_notifyThrottleWindow, () {
      _notifyThrottle = null;
      if (_notifyCoalesced) {
        _notifyCoalesced = false;
        _publishNotify();
      }
    });
  }

  void _publishNotify() {
    // Force a state update so the UI rebuilds. Reconstruct ALL fields (a bare
    // copyWith would clear errorMessage; an omission would drop scannedFiles /
    // selectedPaths) so per-tick rebuilds don't lose the selection used to
    // filter the progress list.
    state = ImportSessionState(
      step: state.step,
      directoryPath: state.directoryPath,
      uploadSets: state.uploadSets,
      completedFiles: state.completedFiles,
      totalFiles: state.totalFiles,
      scannedFiles: state.scannedFiles,
      errorMessage: state.errorMessage,
      selectedPaths: state.selectedPaths,
      cancelled: state.cancelled,
      paused: state.paused,
      cardPaused: state.cardPaused,
      uploadsPaused: state.uploadsPaused,
      cacheUsedBytes: state.cacheUsedBytes,
      connectionProblem: state.connectionProblem,
      networkWaiting: state.networkWaiting,
      notice: state.notice,
      leftOutNote: state.leftOutNote,
      nextNetworkCheckAt: state.nextNetworkCheckAt,
    );
  }

  @override
  void dispose() {
    _notifyThrottle?.cancel();
    _heartbeatTimer?.cancel();
    super.dispose();
  }
}

final importSessionProvider = StateNotifierProvider<ImportSessionNotifier, ImportSessionState>(
  (ref) => ImportSessionNotifier(
    ref.watch(copypartyUploaderProvider),
    ref.watch(copypartyReceiptRepositoryProvider),
    ref.watch(uploadRepositoryProvider),
    ref,
  ),
);

String _stripSlashes(String s) => s.replaceAll(RegExp(r'^/+|/+$'), '');

/// Recreates the picked folder's structure beneath the configured [base]
/// upload path (FB9). The picked folder's OWN name becomes the top-level
/// destination subfolder, and any nested subfolders are preserved under it.
/// e.g. base="/uploads", rootDir="/sd/Camera 01":
///   file="/sd/Camera 01/clip.mp4"          → "/uploads/Camera 01"
///   file="/sd/Camera 01/DCIM/100/clip.mp4" → "/uploads/Camera 01/DCIM/100"
/// A file that somehow sits outside the picked root falls back to [base].
String mirroredUploadPath(String base, String? rootDir, String fileLocalPath) {
  final cleanBase = base.replaceAll(RegExp(r'/+$'), '');
  if (rootDir == null) {
    return base;
  }
  final root = rootDir.replaceAll(RegExp(r'/+$'), '');
  final rootName = root.split('/').where((s) => s.isNotEmpty).isEmpty
      ? ''
      : root.split('/').where((s) => s.isNotEmpty).last;
  if (rootName.isEmpty) {
    return base;
  }

  final slash = fileLocalPath.lastIndexOf('/');
  final fileDir = slash < 0 ? '' : fileLocalPath.substring(0, slash);

  String rel;
  if (fileDir == root) {
    rel = '';
  } else if (fileDir.startsWith('$root/')) {
    rel = fileDir.substring(root.length).replaceAll(RegExp(r'^/+|/+$'), '');
  } else {
    return base; // file outside the picked root — don't guess
  }
  final tail = rel.isEmpty ? rootName : '$rootName/$rel';
  return '$cleanBase/$tail';
}

/// One file's independent re-read of its original (for auto-delete).
class _SourceCheck {
  late Future<String> hash;
  int bytes = 0;
  bool done = false;
}

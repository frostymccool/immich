import 'dart:io';

import 'package:immich_mobile/domain/models/copyparty/copyparty_models.dart';

/// Pairs files in a directory into upload sets based on stem matching.
///
/// Trigger files (e.g. .lrv, .insv) initiate pairing. Other files with the
/// same stem are grouped into the same set.
class CopypartyFilePairer {
  final List<String> triggerExtensions;

  /// Default destination applied to Immich-native files at scan time; non-native
  /// files always default to copyparty only. (batch3 item 22)
  final UploadDestination defaultNativeDestination;

  const CopypartyFilePairer({
    this.triggerExtensions = const ['lrv', 'insv', 'insp'],
    this.defaultNativeDestination = UploadDestination.both,
  });

  /// Parses the persisted setting string ('cpOnly' | 'both' | 'immichOnly').
  static UploadDestination parseDefaultDestination(String s) => switch (s) {
    'cpOnly' => UploadDestination.copypartyOnly,
    'immichOnly' => UploadDestination.immichNative,
    _ => UploadDestination.both,
  };

  // ---------------------------------------------------------------------------
  // Public API
  // ---------------------------------------------------------------------------

  /// Scans a directory (recursively) and returns paired upload sets.
  ///
  /// [onFileFound] is called with the running total each time a file is
  /// discovered, so callers can show live progress.
  Future<List<UploadSet>> scanDirectory(String directoryPath, {void Function(int count)? onFileFound}) async =>
      (await scanDirectoryWithReport(directoryPath, onFileFound: onFileFound)).sets;

  /// Like [scanDirectory], plus what was seen, so an empty result can say why (folder not readable, no
  /// files, or files that are not camera footage).
  Future<({List<UploadSet> sets, FolderScanReport report})> scanDirectoryWithReport(
    String directoryPath, {
    void Function(int count)? onFileFound,
  }) async {
    final dir = Directory(directoryPath);
    if (!dir.existsSync()) {
      return (sets: <UploadSet>[], report: FolderScanReport(path: directoryPath, exists: false));
    }
    final allFiles = await _listFiles(dir, onFileFound: onFileFound);
    final kept = <FileInfo>[];
    final notMedia = <String>[];
    for (final f in allFiles) {
      if (!_isHidden(f) && await _contentIsWrong(f)) {
        notMedia.add(f.path);
      } else {
        kept.add(f);
      }
    }
    final sets = _pairFiles(kept);
    final grouped = sets.fold<int>(0, (n, s) => n + s.files.length);
    final extensions = <String>{for (final f in allFiles) _ext(f.name)}..remove('');
    return (
      sets: sets,
      report: FolderScanReport(
        path: directoryPath,
        exists: true,
        listed: allFiles.length,
        grouped: grouped,
        extensions: extensions.toList()..sort(),
        notMedia: notMedia,
      ),
    );
  }

  /// Bytes read from the start of a file to check it is what its name says.
  static const headerBytes = 16;

  /// Whether [head] (the first bytes of a file) fits its extension [ext]: null when there is no rule for that
  /// type, true when it fits, false when it does not. Videos (MP4/QuickTime family, including Insta360 .insv/.lrv,
  /// DJI .osv/.lrf, GoPro .360, Canon .cr3) need a box type at byte 4; JPEG-type photos (.jpg/.insp) need FF D8;
  /// TIFF-type RAW needs a TIFF header. Bug: the Insta360 app's cache holds small thumbnails named like real
  /// captures (`VID_…_028.insv`, all 467712 bytes of raw pixels); they were imported as footage and made wrong
  /// folders.
  static bool? headerMatches(String ext, List<int> head) {
    if (_isoVideo.contains(ext)) {
      if (head.length < 8) {
        return false;
      }
      return _isoBoxTypes.contains(String.fromCharCodes(head.sublist(4, 8)));
    }
    if (_jpegType.contains(ext)) {
      return head.length >= 3 && head[0] == 0xFF && head[1] == 0xD8 && head[2] == 0xFF;
    }
    if (_tiffRaw.contains(ext)) {
      if (head.length < 4) {
        return false;
      }
      final ii = head[0] == 0x49 && head[1] == 0x49;
      final mm = head[0] == 0x4d && head[1] == 0x4d;
      return (ii &&
              ((head[2] == 42 && head[3] == 0) ||
                  (head[2] == 0x52 && (head[3] == 0x4f || head[3] == 0x53)) ||
                  (head[2] == 0x55 && head[3] == 0))) ||
          (mm && ((head[2] == 0 && head[3] == 42) || (head[2] == 0x4f && head[3] == 0x52)));
    }
    return null;
  }

  static const _isoVideo = {'mp4', 'mov', 'm4v', 'insv', 'lrv', 'osv', 'lrf', '360', 'cr3'};
  static const _isoBoxTypes = {'ftyp', 'moov', 'mdat', 'wide', 'free', 'skip', 'pnot', 'uuid'};
  static const _jpegType = {'jpg', 'jpeg', 'insp'};
  static const _tiffRaw = {'dng', 'nef', 'arw', 'cr2', 'orf', 'rw2'};

  /// True only when the file was read and its first bytes are not its type. An unreadable file is not judged
  /// here (it fails later with its own reason).
  static Future<bool> _contentIsWrong(FileInfo f) async {
    final ext = _ext(f.name);
    if (!_isoVideo.contains(ext) && !_jpegType.contains(ext) && !_tiffRaw.contains(ext)) {
      return false; // no rule for this type: not read
    }
    RandomAccessFile? raf;
    try {
      raf = await File(f.path).open();
      final head = await raf.read(headerBytes);
      return headerMatches(ext, head) == false;
    } catch (_) {
      return false;
    } finally {
      try {
        await raf?.close();
      } catch (_) {}
    }
  }

  /// Pairs a flat list of [FileInfo] objects into upload sets.
  ///
  /// Exposed for unit testing without touching the filesystem.
  List<UploadSet> pairFiles(List<FileInfo> files) => _pairFiles(files);

  // ---------------------------------------------------------------------------
  // Stem normalisation
  // ---------------------------------------------------------------------------

  // Camera vendors that use different prefixes for companion files of the same
  // clip (e.g. LRV_*.lrv and VID_*.mp4 from DJI/GoPro).  Stripping these lets
  // the pairer recognise them as belonging to the same upload set.
  static const _stripPrefixes = ['LRV_', 'VID_', 'LIV_', 'PHO_', 'THM_'];

  // Insta360 names one capture as PREFIX_YYYYMMDD_HHMMSS_LL_NNN, where PREFIX is VID/LRV/IMG/PRO and the
  // two-digit LL differs per file type or lens (VID_..._00_004.insv front lens, VID_..._10_004.insv back lens,
  // LRV_..._01_004.lrv preview proxy). Date, time and sequence NNN identify the capture; LL must not.
  static final _insta360Stem = RegExp(r'^[A-Za-z]{2,4}_(\d{8})_(\d{6})_\d{2}_(\d{3,})$');

  /// Strips the file extension, strips known camera prefixes, then lowercases.
  String normalise(String filename) {
    var stem = filename;

    final dotIdx = stem.lastIndexOf('.');
    if (dotIdx > 0) {
      final isXmp = stem.substring(dotIdx + 1).toLowerCase() == 'xmp';
      stem = stem.substring(0, dotIdx);
      // A sidecar named after the whole file ("DSC_0042.NEF.xmp") belongs with "DSC_0042.NEF".
      final inner = stem.lastIndexOf('.');
      if (isXmp && inner > 0) {
        stem = stem.substring(0, inner);
      }
    }

    final insta = _insta360Stem.firstMatch(stem);
    if (insta != null) {
      return '${insta.group(1)}_${insta.group(2)}_${insta.group(3)}';
    }

    final upper = stem.toUpperCase();
    for (final prefix in _stripPrefixes) {
      if (upper.startsWith(prefix)) {
        stem = stem.substring(prefix.length);
        break;
      }
    }

    return stem.toLowerCase();
  }

  /// Returns the extension of a filename (without the dot), lowercased.
  static String _ext(String filename) {
    final dotIdx = filename.lastIndexOf('.');
    if (dotIdx < 0 || dotIdx == filename.length - 1) {
      return '';
    }
    return filename.substring(dotIdx + 1).toLowerCase();
  }

  // ---------------------------------------------------------------------------
  // Internal pairing logic
  // ---------------------------------------------------------------------------

  static bool _isHidden(FileInfo f) =>
      f.path.split('/').any((part) => part.startsWith('.') && part != '.' && part != '..');

  List<UploadSet> _pairFiles(List<FileInfo> files) {
    // Group files by directory
    final byDir = <String, List<FileInfo>>{};
    for (final f in files) {
      // Hidden files and folders (".thumbnails", "._x.jpg" from a Mac…) are never camera footage.
      if (_isHidden(f)) {
        continue;
      }
      final dir = f.path.substring(0, f.path.lastIndexOf('/'));
      byDir.putIfAbsent(dir, () => []).add(f);
    }

    final sets = <UploadSet>[];

    for (final entry in byDir.entries) {
      sets.addAll(_pairFilesInDirectory(entry.value, dirPath: entry.key));
    }

    return sets;
  }

  List<UploadSet> _pairFilesInDirectory(List<FileInfo> files, {String? dirPath}) {
    // Build stem → [files] map
    final stemMap = <String, List<FileInfo>>{};
    for (final f in files) {
      final stem = normalise(f.name);
      stemMap.putIfAbsent(stem, () => []).add(f);
    }

    // Find stems that contain at least one trigger file
    final triggerStems = <String>{};
    // A group starts from a trigger file (Insta360 by default) OR any photo/video/RAW file, so cards from
    // other cameras (DJI, Nikon, Olympus, GoPro…) are picked up whatever the trigger list says. Side files with
    // the same name (DJI .SRT/.LRF, .XMP, .THM…) join their group; a side file on its own is still skipped.
    for (final entry in stemMap.entries) {
      for (final f in entry.value) {
        final ext = _ext(f.name);
        if (triggerExtensions.contains(ext) || _isNativeImmichFile(ext) || _cameraOriginalExtensions.contains(ext)) {
          triggerStems.add(entry.key);
          break;
        }
      }
    }

    final sets = <UploadSet>[];
    final unpairedFiles = List<FileInfo>.from(files);

    for (final stem in triggerStems) {
      final group = stemMap[stem]!;
      unpairedFiles.removeWhere((f) => group.contains(f));

      final uploadFiles = group.map((f) {
        final ext = _ext(f.name);
        final native = _isNativeImmichFile(ext);
        return UploadFile(
          localPath: f.path,
          filename: f.name,
          sizeBytes: f.sizeBytes,
          lastModifiedMs: f.lastModifiedMs,
          isTriggerFile: triggerExtensions.contains(ext),
          isNativeImmichFile: native,
          // batch3 item 22: apply the configured default for native files.
          destination: native ? defaultNativeDestination : UploadDestination.copypartyOnly,
        );
      }).toList();

      // Sort: trigger files first, then alphabetically
      uploadFiles.sort((a, b) {
        if (a.isTriggerFile != b.isTriggerFile) {
          return a.isTriggerFile ? -1 : 1;
        }
        return a.filename.compareTo(b.filename);
      });

      sets.add(UploadSet(files: uploadFiles, directoryPath: dirPath));
    }

    return sets;
  }

  // ---------------------------------------------------------------------------
  // Filesystem scanning
  // ---------------------------------------------------------------------------

  Future<List<FileInfo>> _listFiles(Directory dir, {void Function(int count)? onFileFound}) async {
    final result = <FileInfo>[];
    await for (final entity in dir.list(recursive: true, followLinks: true)) {
      if (entity is File) {
        try {
          final stat = entity.statSync();
          result.add(
            FileInfo(
              path: entity.path,
              name: entity.path.split('/').last,
              sizeBytes: stat.size,
              lastModifiedMs: stat.modified.millisecondsSinceEpoch,
            ),
          );
          onFileFound?.call(result.length);
        } catch (_) {
          // Skip files we can't stat
        }
      }
    }
    return result;
  }

  // Files Immich handles natively (no need to route through copyparty)
  static const _nativeImmichExtensions = {
    'jpg',
    'jpeg',
    'png',
    'gif',
    'webp',
    'heic',
    'heif',
    'mp4',
    'mov',
    'avi',
    'mkv',
    'webm',
    'raw',
    'dng',
    'arw',
    'cr2',
    'cr3',
    'nef',
    'orf',
    'rw2',
  };

  static bool _isNativeImmichFile(String ext) => _nativeImmichExtensions.contains(ext);

  /// Camera originals Immich does not take, which still start a group (copyparty only): DJI Osmo 360 `.osv`
  /// and GoPro MAX `.360`. Their same-name previews (`.lrf`, `.lrv`, `.thm`) join the group.
  static const _cameraOriginalExtensions = {'osv', '360'};

  /// The XMP sidecar in [files] (one group) that belongs to [media], or null: `<file name>.xmp` (for example
  /// `DSC_0042.NEF.xmp`) first, else `<name without extension>.xmp` (`DSC_0042.xmp`).
  static UploadFile? xmpSidecarFor(List<UploadFile> files, UploadFile media) {
    final whole = '${media.filename}.xmp'.toLowerCase();
    final dot = media.filename.lastIndexOf('.');
    final base = '${dot > 0 ? media.filename.substring(0, dot) : media.filename}.xmp'.toLowerCase();
    UploadFile? byBase;
    for (final f in files) {
      if (identical(f, media)) {
        continue;
      }
      final n = f.filename.toLowerCase();
      if (n == whole) {
        return f;
      }
      if (n == base) {
        byBase = f;
      }
    }
    return byBase;
  }

  /// Whether a filename is a media type Immich would ingest. Used to decide if
  /// the Immich axis applies to a file when its intended destination isn't
  /// otherwise known (e.g. a stored receipt). Errs toward applicable for safety.
  static bool isNativeImmichFilename(String filename) {
    final dot = filename.lastIndexOf('.');
    if (dot < 0 || dot == filename.length - 1) {
      return false;
    }
    return _isNativeImmichFile(filename.substring(dot + 1).toLowerCase());
  }
}

/// Lightweight file descriptor used during scanning.
class FileInfo {
  final String path;
  final String name;
  final int sizeBytes;
  final int lastModifiedMs;

  const FileInfo({required this.path, required this.name, required this.sizeBytes, required this.lastModifiedMs});
}

/// What a folder scan saw.
class FolderScanReport {
  final String path;

  /// False when the app could not open the folder at this path at all.
  final bool exists;

  /// Files listed in the folder and its subfolders.
  final int listed;

  /// Files that formed upload groups (camera footage and its side files).
  final int grouped;

  /// Of [grouped], files already in the current import (not offered again).
  final int alreadyQueued;

  /// File types seen (lower case, no dot).
  final List<String> extensions;

  /// Files left out because their first bytes are not what their name says (paths).
  final List<String> notMedia;

  const FolderScanReport({
    required this.path,
    required this.exists,
    this.listed = 0,
    this.grouped = 0,
    this.alreadyQueued = 0,
    this.extensions = const [],
    this.notMedia = const [],
  });

  FolderScanReport withAlreadyQueued(int n) => FolderScanReport(
    path: path,
    exists: exists,
    listed: listed,
    grouped: grouped,
    alreadyQueued: n,
    extensions: extensions,
    notMedia: notMedia,
  );

  String get logLine =>
      'scan $path: exists=$exists listed=$listed grouped=$grouped alreadyQueued=$alreadyQueued '
      'types=${extensions.join(',')} notMedia=${notMedia.length}'
      '${notMedia.isEmpty ? '' : ' (${notMedia.take(5).map((p) => p.split('/').last).join(', ')}'
                '${notMedia.length > 5 ? ', …' : ''})'}';

  /// Says which files were left out as not really photos or videos, or null when none were.
  String? get leftOutNote => notMediaNote(notMedia);

  /// Why nothing new was offered, in words.
  String get emptyReason {
    if (!exists) {
      return 'The app could not open this folder ($path). If it is on a second card reader or USB drive, '
          'pick it again from the card\'s top level, then open the folder.';
    }
    if (listed == 0) {
      return 'The app found no files in this folder ($path). Android may not be letting the app read this '
          'storage: pick the card again, or check the app has "All files access".';
    }
    if (grouped == 0 && notMedia.isNotEmpty) {
      return notMediaNote(notMedia)!;
    }
    if (grouped == 0) {
      return 'None of the $listed file${listed == 1 ? '' : 's'} here look like camera footage '
          '(types found: ${extensions.isEmpty ? 'none' : extensions.join(', ')}). Add the type to File matching in '
          'Settings if it should be imported.';
    }
    if (alreadyQueued >= grouped) {
      return 'All $grouped file${grouped == 1 ? ' in this folder is' : 's in this folder are'} already in this import.';
    }
    return 'No new files found in that folder.';
  }
}

/// One sentence about files left out because their content is not what their name says, or null for none.
String? notMediaNote(List<String> paths) {
  if (paths.isEmpty) {
    return null;
  }
  final n = paths.length;
  final examples = paths.take(2).map((p) => p.split('/').last).join(', ');
  return '$n file${n == 1 ? ' was' : 's were'} left out: named like camera footage but not a photo or video inside '
      '(for example $examples). These are usually thumbnails a camera app keeps in its cache; the real files are '
      'elsewhere.';
}

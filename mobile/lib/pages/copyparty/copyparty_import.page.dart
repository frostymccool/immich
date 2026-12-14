import 'dart:async';
import 'dart:io';
import 'dart:math';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:hooks_riverpod/hooks_riverpod.dart';
import 'package:immich_mobile/domain/models/copyparty/copyparty_models.dart';
import 'package:immich_mobile/extensions/build_context_extensions.dart';
import 'package:immich_mobile/pages/copyparty/bridge_link_import.page.dart';
import 'package:immich_mobile/providers/api.provider.dart';
import 'package:immich_mobile/providers/copyparty/copyparty.provider.dart';
import 'package:immich_mobile/providers/infrastructure/settings.provider.dart';
import 'package:immich_mobile/services/copyparty/copyparty_auto_folder.dart';
import 'package:immich_mobile/services/copyparty/copyparty_file_pairer.dart';
import 'package:immich_mobile/services/copyparty/copyparty_run_rules.dart';
import 'package:immich_mobile/services/copyparty/copyparty_saved_hashes.dart';
import 'package:immich_mobile/services/copyparty/copyparty_uploader.service.dart';
import 'package:immich_mobile/utils/bytes_units.dart';
import 'package:immich_mobile/utils/upload_speed_calculator.dart';
import 'package:permission_handler/permission_handler.dart';
import 'package:share_plus/share_plus.dart';

/// Pick a folder via SAF and push the "Add folders" selection page for it —
/// the same flow the active-import progress screen's "Add folders" button
/// uses, but callable from anywhere (e.g. the settings page's own "Add"
/// button, so adding more folders to a running background import doesn't
/// require first opening the progress screen). Safe to call even when
/// [context] isn't inside a live [CopypartyImportPage] — appendSelectedSets
/// on the notifier is what actually queues the work, not page state.
Future<void> pickAndAddFoldersToImport(BuildContext context) async {
  const safChannel = MethodChannel('immich/saf_picker');
  String? path;
  try {
    path = await safChannel.invokeMethod<String?>('pickDirectory');
  } on PlatformException catch (e) {
    if (context.mounted) {
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text('Picker error: ${e.message}')));
    }
    return;
  }
  if (path == null || !context.mounted) {
    return;
  }
  await Navigator.of(
    context,
  ).push(MaterialPageRoute<void>(builder: (_) => _AddFoldersSelectionPage(directoryPath: path!)));
}

/// The full multi-step "Import from Memory Card" flow.
///
/// Steps: directory picker → scan → options → progress → completion
class CopypartyImportPage extends ConsumerStatefulWidget {
  const CopypartyImportPage({super.key});

  @override
  ConsumerState<CopypartyImportPage> createState() => _CopypartyImportPageState();
}

class _CopypartyImportPageState extends ConsumerState<CopypartyImportPage> {
  @override
  Widget build(BuildContext context) {
    final session = ref.watch(importSessionProvider);
    final isUploading = session.step == ImportSessionStep.uploading;

    // FB6: no "stay / continue in background" dialog. While uploading, allow the
    // pop and just let it continue in the background (don't reset the session).
    // When not uploading, popping resets the session for a clean next run.
    return PopScope(
      canPop: true,
      onPopInvokedWithResult: (didPop, _) {
        if (didPop && !isUploading) {
          ref.read(importSessionProvider.notifier).reset();
        }
      },
      child: Scaffold(
        appBar: AppBar(title: const Text('Import from Memory Card'), centerTitle: false),
        // Q4: SelectionArea makes all the text on these pages long-press
        // selectable + copyable (helpful for support / sharing values).
        body: SelectionArea(
          child: Column(
            children: [
              if (session.step != ImportSessionStep.idle && session.step != ImportSessionStep.scanning)
                _UploadStateBanner(session: session),
              if (session.step == ImportSessionStep.uploading && (session.cardPaused || session.uploadsPaused))
                _PartialPauseBanner(session: session),
              Expanded(
                child: switch (session.step) {
                  ImportSessionStep.idle => const _DirectoryPickerStep(),
                  ImportSessionStep.scanning => _ScanningStep(session),
                  ImportSessionStep.options => _OptionsStep(session),
                  ImportSessionStep.uploading => _UploadProgressStep(
                    session,
                    onCancel: () => ref.read(importSessionProvider.notifier).stopUpload(),
                    onAddFolders: () => pickAndAddFoldersToImport(context),
                  ),
                  ImportSessionStep.complete => _CompletionStep(session),
                },
              ),
            ],
          ),
        ),
      ),
    );
  }
}

/// The upload's state in words, above the current step: "Waiting for network" (automatic, with
/// the next check time), "Needs attention" (with the action), or "Paused by you". Nothing is
/// shown while uploading normally.
class _UploadStateBanner extends StatelessWidget {
  final ImportSessionState session;
  const _UploadStateBanner({required this.session});

  @override
  Widget build(BuildContext context) {
    final problem = session.connectionProblem;
    final scheme = context.colorScheme;
    final String title;
    final String? body;
    final Color background;
    final Color foreground;
    final Widget icon;
    if (session.networkWaiting && problem != null) {
      final next = session.nextNetworkCheckAt;
      title = 'Waiting for network';
      String two(int n) => n.toString().padLeft(2, '0');
      body = next == null
          ? problem
          : '$problem\nNext check at ${two(next.hour)}:${two(next.minute)}:${two(next.second)}.';
      background = scheme.tertiaryContainer;
      foreground = scheme.onTertiaryContainer;
      icon = SizedBox(width: 18, height: 18, child: CircularProgressIndicator(strokeWidth: 2, color: foreground));
    } else if (problem != null) {
      title = 'Needs attention';
      body = problem.startsWith('Needs attention. ') ? problem.substring('Needs attention. '.length) : problem;
      background = scheme.errorContainer;
      foreground = scheme.onErrorContainer;
      icon = Icon(Icons.wifi_off_rounded, color: foreground, size: 20);
    } else if (session.notice != null) {
      title = 'Originals are being kept';
      body = session.notice!;
      background = scheme.secondaryContainer;
      foreground = scheme.onSecondaryContainer;
      icon = Icon(Icons.sd_card_alert_outlined, color: foreground, size: 20);
    } else if (session.paused && session.step == ImportSessionStep.uploading) {
      title = 'Paused by you';
      body = 'Resume below to continue. Files already sent are not sent again.';
      background = scheme.secondaryContainer;
      foreground = scheme.onSecondaryContainer;
      icon = Icon(Icons.pause_circle_outline_rounded, color: foreground, size: 20);
    } else {
      return const SizedBox.shrink();
    }
    final lines = body.split('\n');
    return Container(
      width: double.infinity,
      margin: const EdgeInsets.fromLTRB(12, 8, 12, 0),
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 10),
      decoration: BoxDecoration(color: background, borderRadius: BorderRadius.circular(8)),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          icon,
          const SizedBox(width: 8),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(title, style: context.textTheme.titleSmall?.copyWith(color: foreground)),
                const SizedBox(height: 2),
                Text(lines.first, style: context.textTheme.bodyMedium?.copyWith(color: foreground)),
                for (final extra in lines.skip(1))
                  Padding(
                    padding: const EdgeInsets.only(top: 4),
                    child: Text(extra, style: context.textTheme.bodySmall?.copyWith(color: foreground)),
                  ),
              ],
            ),
          ),
        ],
      ),
    );
  }
}

/// What is paused when only part of the run is: the card copy, the uploads, or both. Each line has its own
/// Resume.
class _PartialPauseBanner extends ConsumerWidget {
  final ImportSessionState session;
  const _PartialPauseBanner({required this.session});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final scheme = context.colorScheme;
    final notifier = ref.read(importSessionProvider.notifier);
    Widget line(IconData icon, String title, String body, VoidCallback onResume) => Container(
      width: double.infinity,
      margin: const EdgeInsets.fromLTRB(12, 8, 12, 0),
      padding: const EdgeInsets.fromLTRB(12, 8, 4, 8),
      decoration: BoxDecoration(color: scheme.secondaryContainer, borderRadius: BorderRadius.circular(8)),
      child: Row(
        children: [
          Icon(icon, color: scheme.onSecondaryContainer, size: 20),
          const SizedBox(width: 8),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(title, style: context.textTheme.titleSmall?.copyWith(color: scheme.onSecondaryContainer)),
                Text(body, style: context.textTheme.bodySmall?.copyWith(color: scheme.onSecondaryContainer)),
              ],
            ),
          ),
          TextButton.icon(onPressed: onResume, icon: const Icon(Icons.play_arrow_rounded), label: const Text('Resume')),
        ],
      ),
    );
    return Column(
      children: [
        if (session.cardPaused)
          line(
            Icons.sd_card_outlined,
            'Card copy paused',
            session.uploadsPaused
                ? 'Nothing is read from the memory card.'
                : 'Files already in the phone cache keep uploading. Nothing else is read from the memory card, '
                      'including the check before deleting an original.',
            notifier.resumeCardCopy,
          ),
        if (session.uploadsPaused)
          line(
            Icons.cloud_upload_outlined,
            'Uploads paused',
            session.cardPaused
                ? 'Nothing is being sent.'
                : 'The memory card keeps copying into the phone cache, up to its size limit. Nothing is sent.',
            notifier.resumeUploadsOnly,
          ),
      ],
    );
  }
}

// ---------------------------------------------------------------------------
// Add-folders selection page (item 4)
//
// When the user taps "Add folders" during an active/finished import, we scan
// the picked folder off to the side and show this normal selection page so they
// can pick exactly which files to append — instead of silently queuing them all.
// ---------------------------------------------------------------------------

class _AddFoldersSelectionPage extends ConsumerStatefulWidget {
  final String directoryPath;
  const _AddFoldersSelectionPage({required this.directoryPath});

  @override
  ConsumerState<_AddFoldersSelectionPage> createState() => _AddFoldersSelectionPageState();
}

class _AddFoldersSelectionPageState extends ConsumerState<_AddFoldersSelectionPage> {
  List<UploadSet>? _sets;
  String? _error;

  /// Why the scan offered nothing (folder unreadable, no files, no camera files, all already queued).
  String? _emptyReason;
  String? _leftOutNote;
  final Set<String> _selectedPaths = {};
  final Map<String, UploadDestination> _destinationOverrides = {};
  bool _adding = false;
  // Tracks manual selection changes so the post-verify smart-default below
  // never clobbers a choice the user already made. (staged-preference sweep
  // follow-up: this page was defaulting to "select everything" and never
  // revising it once server verification landed, unlike the initial picker.)
  bool _userTouched = false;

  // Automatic folders for the added groups, worked out right after the scan (null while working, or off),
  // and the user's picks or typed names (proposed name → chosen name), as on the first import's options.
  AutoFolderPlan? _folderPlan;
  Future<AutoFolderPlan?>? _planning;
  bool _planningFolders = false;
  final Map<String, String> _folderRenames = {};

  /// Delete the originals of THESE files after upload: starts from the setting, changed here for this import
  /// only (for example off while testing). Null until first shown (= the setting).
  bool? _deleteOriginals;

  AutoFolderPlan? get _effectivePlan => _folderPlan?.renamed(_folderRenames);

  void _pickFolderName(String proposed, String chosen) {
    setState(() {
      if (chosen == proposed) {
        _folderRenames.remove(proposed);
      } else {
        _folderRenames[proposed] = chosen;
      }
    });
    ref.read(copypartyLoggerProvider).log('auto folder chosen by user (add folders): "$proposed" -> "$chosen"');
  }

  Future<void> _renameFolder(String proposed) async {
    final controller = TextEditingController(text: _folderRenames[proposed] ?? proposed);
    final chosen = await showDialog<String>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Folder name'),
        content: TextField(
          controller: controller,
          autofocus: true,
          decoration: const InputDecoration(helperText: 'Also the album name in Immich'),
          onSubmitted: (v) => Navigator.of(ctx).pop(v),
        ),
        actions: [
          TextButton(onPressed: () => Navigator.of(ctx).pop(), child: const Text('Cancel')),
          TextButton(onPressed: () => Navigator.of(ctx).pop(controller.text), child: const Text('Save')),
        ],
      ),
    );
    controller.dispose();
    final clean = chosen == null ? '' : sanitizeFolderName(chosen);
    if (clean.isEmpty || !mounted) {
      return;
    }
    setState(() => _folderRenames[proposed] = clean);
    ref.read(copypartyLoggerProvider).log('auto folder renamed by user (add folders): "$proposed" -> "$clean"');
  }

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addPostFrameCallback((_) => _scan());
  }

  Future<AutoFolderPlan?> _plan(List<UploadSet> sets) async {
    if (!ref.read(appConfigProvider).copyparty.autoFolders) {
      return null;
    }
    if (mounted) {
      setState(() => _planningFolders = true);
    }
    try {
      final plan = await ref.read(autoFolderServiceProvider).plan(sets);
      if (mounted) {
        setState(() => _folderPlan = plan);
      }
      return plan;
    } catch (e) {
      ref.read(copypartyLoggerProvider).log('auto folders: planning failed ($e); using the upload path');
      return null;
    } finally {
      if (mounted) {
        setState(() => _planningFolders = false);
      }
    }
  }

  Future<void> _scan() async {
    try {
      final scanned = await ref.read(importSessionProvider.notifier).scanFoldersWithReport([widget.directoryPath]);
      final sets = scanned.sets;
      if (!mounted) {
        return;
      }
      _emptyReason = scanned.reports.isEmpty ? null : scanned.reports.first.emptyReason;
      _leftOutNote = notMediaNote(scanned.reports.expand((r) => r.notMedia).toList());
      _planning = _plan(sets);
      setState(() {
        _sets = sets;
        // Default: everything selected (this is a deliberate "add" action).
        _selectedPaths
          ..clear()
          ..addAll(sets.expand((s) => s.files).map((f) => f.localPath));
      });
      // Resolve live server status for the scanned groups — without this the
      // summaries sat on "checking server…" forever. (batch3 item 13)
      unawaited(
        ref.read(importSessionProvider.notifier).verifySetsAgainstServer(sets).then((_) {
          if (!mounted) {
            return;
          }
          setState(() {
            // Same smart default as the initial picker (_OptionsStepState):
            // once we actually know what's already on the server, untick the
            // files that are already there instead of leaving every file
            // (including ones already fully uploaded) selected forever.
            // Skipped if the user already changed the selection by hand.
            if (!_userTouched) {
              _selectedPaths
                ..clear()
                ..addAll(
                  sets.expand((s) => s.files).where((f) => !_OptionsStepState._looksPresent(f)).map((f) => f.localPath),
                );
            }
          });
        }),
      );
    } catch (e) {
      if (!mounted) {
        return;
      }
      setState(() => _error = 'Scan failed: $e');
    }
  }

  UploadDestination _destinationFor(UploadFile file) => _destinationOverrides[file.localPath] ?? file.destination;

  void _toggleGroup(UploadSet set, bool select) {
    setState(() {
      _userTouched = true;
      for (final f in set.files) {
        if (select) {
          _selectedPaths.add(f.localPath);
        } else {
          _selectedPaths.remove(f.localPath);
        }
      }
    });
  }

  void _toggleFile(String path, bool select) {
    setState(() {
      _userTouched = true;
      if (select) {
        _selectedPaths.add(path);
      } else {
        _selectedPaths.remove(path);
      }
    });
  }

  Future<void> _add() async {
    final sets = _sets;
    if (sets == null || _adding) {
      return;
    }
    setState(() => _adding = true);
    final deleteOriginals = _deleteOriginals ?? ref.read(appConfigProvider).copyparty.autoDeleteAfterVerify;
    // Commit destination overrides onto the scanned files before appending.
    for (final set in sets) {
      for (final file in set.files) {
        file.deleteOriginalOverride = deleteOriginals;
        final override = _destinationOverrides[file.localPath];
        if (override != null) {
          file.destination = override;
        }
      }
    }
    // Automatic folders apply to added folders too (no editing step here: the names are shown on the cards'
    // destination after upload and in the log).
    final plan = (await (_planning ?? _plan(sets)))?.renamed(_folderRenames);
    if (plan != null) {
      final base = ref.read(appConfigProvider).copyparty.uploadPath;
      for (final set in sets) {
        final name = plan.folderBySet[set.id];
        for (final f in set.files) {
          f.uploadPathOverride = name == null ? null : autoFolderUploadPath(base, name);
        }
      }
    }
    await ref.read(importSessionProvider.notifier).appendSelectedSets(sets, Set.of(_selectedPaths));
    if (mounted) {
      Navigator.of(context).pop();
    }
  }

  @override
  Widget build(BuildContext context) {
    final sets = _sets;
    return Scaffold(
      appBar: AppBar(title: const Text('Add folders'), centerTitle: false),
      body: SelectionArea(
        child: _error != null
            ? Center(
                child: Padding(
                  padding: const EdgeInsets.all(24),
                  child: Text(_error!, style: TextStyle(color: context.colorScheme.error)),
                ),
              )
            : sets == null
            ? const Center(child: CircularProgressIndicator())
            : sets.isEmpty
            ? Center(
                child: Padding(
                  padding: const EdgeInsets.all(24),
                  child: Text(_emptyReason ?? 'No new files found in that folder.', textAlign: TextAlign.center),
                ),
              )
            : _buildList(context, sets),
      ),
    );
  }

  Widget _buildList(BuildContext context, List<UploadSet> sets) {
    final allFiles = sets.expand((s) => s.files).toList();
    final selectedFiles = allFiles.where((f) => _selectedPaths.contains(f.localPath)).toList();
    final selectedCount = selectedFiles.length;
    final selectedBytes = selectedFiles.fold<int>(0, (s, f) => s + f.sizeBytes);
    final allSelected = selectedCount == allFiles.length;

    return Column(
      children: [
        Container(
          color: context.colorScheme.surfaceContainer,
          padding: const EdgeInsets.fromLTRB(16, 8, 8, 8),
          child: Row(
            children: [
              const Icon(Icons.create_new_folder_outlined, size: 20),
              const SizedBox(width: 8),
              Expanded(
                child: Text(
                  '$selectedCount / ${allFiles.length} files '
                  '(${formatHumanReadableBytes(selectedBytes, 1)})',
                  style: context.textTheme.bodyMedium?.copyWith(fontWeight: FontWeight.w500),
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                ),
              ),
              TextButton(
                onPressed: () => setState(() {
                  _userTouched = true;
                  if (allSelected) {
                    _selectedPaths.clear();
                  } else {
                    _selectedPaths
                      ..clear()
                      ..addAll(allFiles.map((f) => f.localPath));
                  }
                }),
                child: Text(allSelected ? 'Deselect All' : 'Select All'),
              ),
            ],
          ),
        ),
        Expanded(
          child: ListView.builder(
            itemCount: sets.length,
            itemBuilder: (ctx, i) => _SelectableUploadSetTile(
              set: sets[i],
              rootPath: widget.directoryPath,
              selectedPaths: _selectedPaths,
              getDestination: _destinationFor,
              onToggleGroup: (select) => _toggleGroup(sets[i], select),
              onToggleFile: _toggleFile,
              onDestinationChange: (path, dest) => setState(() => _destinationOverrides[path] = dest),
              destFolder: _effectivePlan?.folderBySet[sets[i].id],
            ),
          ),
        ),
        SafeArea(
          child: Padding(
            padding: const EdgeInsets.all(16.0),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              children: [
                if (_leftOutNote != null) _LeftOutNote(text: _leftOutNote!),
                // Where the added files go, with the same name choices as the first import's options.
                _DestinationBanner(
                  planning: _planningFolders,
                  plan: _folderPlan,
                  renames: _folderRenames,
                  onRename: (p) => unawaited(_renameFolder(p)),
                  onPick: _pickFolderName,
                ),
                _DeleteOriginalsSwitch(value: _deleteOriginals, onChanged: (v) => setState(() => _deleteOriginals = v)),
                SizedBox(
                  width: double.infinity,
                  child: FilledButton.icon(
                    onPressed: selectedCount > 0 && !_adding && !_planningFolders ? _add : null,
                    icon: _adding
                        ? const SizedBox(width: 18, height: 18, child: CircularProgressIndicator(strokeWidth: 2))
                        : const Icon(Icons.playlist_add_rounded),
                    label: Text('Add $selectedCount file${selectedCount == 1 ? '' : 's'} to upload'),
                    style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(52)),
                  ),
                ),
              ],
            ),
          ),
        ),
      ],
    );
  }
}

// ---------------------------------------------------------------------------
// Step 1: Folder picker — browse and scan in one tap
// ---------------------------------------------------------------------------

class _DirectoryPickerStep extends ConsumerStatefulWidget {
  const _DirectoryPickerStep();

  @override
  ConsumerState<_DirectoryPickerStep> createState() => _DirectoryPickerStepState();
}

class _DirectoryPickerStepState extends ConsumerState<_DirectoryPickerStep> {
  static const _safChannel = MethodChannel('immich/saf_picker');

  String? _selectedPath;
  bool _picking = false;

  Future<void> _browse() async {
    setState(() => _picking = true);
    try {
      final path = await _safChannel.invokeMethod<String?>('pickDirectory');
      if (path != null && mounted) {
        setState(() => _selectedPath = path);
        await _scanWithPermissionCheck(path);
      }
    } on PlatformException catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text('Picker error: ${e.message}')));
      }
    } finally {
      if (mounted) {
        setState(() => _picking = false);
      }
    }
  }

  Future<void> _scanWithPermissionCheck(String path) async {
    if (Platform.isAndroid) {
      final granted = await Permission.manageExternalStorage.isGranted;
      if (!granted) {
        if (!mounted) {
          return;
        }
        final goToSettings = await showDialog<bool>(
          context: context,
          builder: (ctx) => AlertDialog(
            title: const Text('All Files Access Required'),
            content: const Text(
              'Scanning USB drives and SD cards requires '
              '"All files access" (MANAGE_EXTERNAL_STORAGE).\n\n'
              'Tap "Open Settings", then switch on "Allow access to manage all '
              'files" for Immich. If it does not open, go to Settings → Apps → '
              'Special app access → All files access → Immich.\n\n'
              'This is a one-time step.',
            ),
            actions: [
              TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('Cancel')),
              FilledButton(onPressed: () => Navigator.pop(ctx, true), child: const Text('Open Settings')),
            ],
          ),
        );
        if (goToSettings == true) {
          // Opens the dedicated "All files access" screen for this app; the
          // generic app-info page (openAppSettings) does not list it.
          final status = await Permission.manageExternalStorage.request();
          if (status.isGranted && mounted) {
            unawaited(ref.read(importSessionProvider.notifier).scan(path));
          }
        }
        return;
      }
    }
    unawaited(ref.read(importSessionProvider.notifier).scan(path));
  }

  @override
  Widget build(BuildContext context) {
    final errorMessage = ref.watch(importSessionProvider.select((s) => s.errorMessage));
    return Padding(
      padding: const EdgeInsets.all(24.0),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Text('Select Folder to Import', style: context.textTheme.titleLarge),
          const SizedBox(height: 8),
          Text(
            'Choose the folder on your memory card or USB drive that contains '
            'files to upload. Subfolders are included automatically.\n\n'
            'If multiple USB devices are connected, the picker will show all of '
            'them — tap the device that contains your files, then navigate to '
            'the desired folder.',
            style: context.textTheme.bodyMedium?.copyWith(color: context.colorScheme.onSurface.withValues(alpha: 0.7)),
          ),
          if (errorMessage != null) ...[
            const SizedBox(height: 16),
            Container(
              padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 10),
              decoration: BoxDecoration(
                color: context.colorScheme.errorContainer,
                borderRadius: BorderRadius.circular(8),
              ),
              child: Row(
                children: [
                  Icon(Icons.error_outline, color: context.colorScheme.onErrorContainer, size: 18),
                  const SizedBox(width: 8),
                  Expanded(
                    child: SelectableText(
                      errorMessage,
                      style: context.textTheme.bodySmall?.copyWith(color: context.colorScheme.onErrorContainer),
                    ),
                  ),
                ],
              ),
            ),
          ],
          if (_selectedPath != null) ...[
            const SizedBox(height: 16),
            Container(
              padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 10),
              decoration: BoxDecoration(
                color: context.colorScheme.surfaceContainer,
                borderRadius: BorderRadius.circular(8),
              ),
              child: Row(
                children: [
                  Icon(Icons.folder_rounded, color: context.primaryColor, size: 20),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Text(_selectedPath!, style: context.textTheme.bodySmall?.copyWith(fontFamily: 'monospace')),
                  ),
                ],
              ),
            ),
          ],
          const Spacer(),
          FilledButton.icon(
            onPressed: _picking ? null : _browse,
            icon: _picking
                ? const SizedBox(width: 16, height: 16, child: CircularProgressIndicator(strokeWidth: 2))
                : const Icon(Icons.folder_open_rounded),
            label: const Text('Browse for Folder'),
            style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(52)),
          ),
          // Only with the optional import bridge set up: nothing else on this page needs it.
          if (ref.watch(appConfigProvider.select((c) => c.copyparty.bridgeUrl)).trim().isNotEmpty) ...[
            const SizedBox(height: 12),
            OutlinedButton.icon(
              onPressed: () => unawaited(
                Navigator.of(context).push(MaterialPageRoute(builder: (_) => const BridgeLinkImportPage())),
              ),
              icon: const Icon(Icons.link_rounded),
              label: const Text('Add from a shared album link'),
              style: OutlinedButton.styleFrom(minimumSize: const Size.fromHeight(48)),
            ),
          ],
        ],
      ),
    );
  }
}

// ---------------------------------------------------------------------------
// Step 2: Scanning
// ---------------------------------------------------------------------------

class _ScanningStep extends StatelessWidget {
  final ImportSessionState session;
  const _ScanningStep(this.session);

  @override
  Widget build(BuildContext context) {
    final count = session.scannedFiles;
    return Center(
      child: Column(
        mainAxisAlignment: MainAxisAlignment.center,
        children: [
          const CircularProgressIndicator.adaptive(),
          const SizedBox(height: 24),
          const Text('Scanning directory for files…'),
          if (count > 0) ...[
            const SizedBox(height: 8),
            Text('$count file${count == 1 ? '' : 's'} found', style: context.textTheme.bodySmall),
          ],
        ],
      ),
    );
  }
}

// ---------------------------------------------------------------------------
// Step 3: Options / scan results — checkboxes, folder info, destinations
// ---------------------------------------------------------------------------

class _OptionsStep extends ConsumerStatefulWidget {
  final ImportSessionState session;
  const _OptionsStep(this.session);

  @override
  ConsumerState<_OptionsStep> createState() => _OptionsStepState();
}

class _OptionsStepState extends ConsumerState<_OptionsStep> {
  late Set<String> _selectedPaths;
  final Map<String, UploadDestination> _destinationOverrides = {};

  bool _verifying = false;
  bool _verifyFailed = false;
  bool _userTouched = false;

  // Cancellation for the background Immich-by-checksum pass: it hashes every
  // native file on the card, so leaving the picker or starting a new verify
  // must stop the in-flight pass rather than let it keep reading the card and
  // mutating shared UploadFile.verification objects. Each _verify() run bumps
  // the generation; a loop iteration bails the moment its generation is stale
  // or the widget is disposed. (Adversarial review HIGH 2/3)
  bool _disposed = false;
  int _verifyGeneration = 0;

  // Automatic destination folders ("<Place> <YYYY-MM-DD> <Camera>"): the proposal, whether it is still
  // being worked out, and the user's renames (proposed name → chosen name).
  AutoFolderPlan? _folderPlan;
  bool _planningFolders = false;
  final Map<String, String> _folderRenames = {};

  /// Delete the originals of THESE files after upload: starts from the setting, changed here for this import
  /// only (for example off while testing). Null until first shown (= the setting).
  bool? _deleteOriginals;

  @override
  void dispose() {
    _disposed = true;
    super.dispose();
  }

  @override
  void initState() {
    super.initState();
    // FB3: don't block — show everything ticked immediately, then verify
    // status lazily against the server. Default selection is refined once
    // verification lands (unless the user has already changed it).
    _selectedPaths = _allPaths(widget.session.uploadSets);
    WidgetsBinding.instance.addPostFrameCallback((_) => _planFoldersThenVerify());
    WidgetsBinding.instance.addPostFrameCallback((_) => _checkLocalCache());
  }

  /// With "Name folders automatically" on, work out each set's folder first (a few small reads per set
  /// and at most two short lookups), so the server check below looks in the right folders.
  Future<void> _planFoldersThenVerify() async {
    if (ref.read(appConfigProvider).copyparty.autoFolders) {
      setState(() => _planningFolders = true);
      AutoFolderPlan? plan;
      try {
        plan = await ref.read(autoFolderServiceProvider).plan(widget.session.uploadSets);
      } catch (e) {
        ref.read(copypartyLoggerProvider).log('auto folders: planning failed ($e); using the upload path');
      }
      if (!mounted) {
        return;
      }
      setState(() {
        _folderPlan = plan;
        _planningFolders = false;
      });
    }
    await _verify();
  }

  AutoFolderPlan? get _effectivePlan => _folderPlan?.renamed(_folderRenames);

  /// The automatic folder (full server path) for a file, or null when automatic folders are off.
  String? _autoFolderPathFor(UploadFile f) {
    final plan = _effectivePlan;
    if (plan == null) {
      return null;
    }
    for (final set in widget.session.uploadSets) {
      if (set.files.contains(f)) {
        final name = plan.folderBySet[set.id];
        return name == null ? null : autoFolderUploadPath(ref.read(appConfigProvider).copyparty.uploadPath, name);
      }
    }
    return null;
  }

  Future<void> _renameFolder(String proposed) async {
    final current = _folderRenames[proposed] ?? proposed;
    final controller = TextEditingController(text: current);
    final chosen = await showDialog<String>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Folder name'),
        content: TextField(
          controller: controller,
          autofocus: true,
          decoration: const InputDecoration(helperText: 'Also the album name in Immich'),
          onSubmitted: (v) => Navigator.of(ctx).pop(v),
        ),
        actions: [
          TextButton(onPressed: () => Navigator.of(ctx).pop(), child: const Text('Cancel')),
          TextButton(onPressed: () => Navigator.of(ctx).pop(controller.text), child: const Text('Save')),
        ],
      ),
    );
    controller.dispose();
    if (chosen == null || !mounted) {
      return;
    }
    final clean = sanitizeFolderName(chosen);
    if (clean.isEmpty) {
      return;
    }
    setState(() => _folderRenames[proposed] = clean);
    ref.read(copypartyLoggerProvider).log('auto folder renamed by user: "$proposed" -> "$clean"');
    unawaited(_verify());
  }

  void _pickFolderName(String proposed, String chosen) {
    setState(() {
      if (chosen == proposed) {
        _folderRenames.remove(proposed);
      } else {
        _folderRenames[proposed] = chosen;
      }
    });
    ref.read(copypartyLoggerProvider).log('auto folder chosen by user: "$proposed" -> "$chosen"');
    unawaited(_verify());
  }

  /// Sends every file of each set to its automatic folder (or clears that when automatic folders are off).
  void _applyFolders() {
    final plan = _effectivePlan;
    final base = ref.read(appConfigProvider).copyparty.uploadPath;
    for (final set in widget.session.uploadSets) {
      final name = plan?.folderBySet[set.id];
      for (final f in set.files) {
        f.uploadPathOverride = name == null ? null : autoFolderUploadPath(base, name);
      }
    }
  }

  /// Purely local, no-network check for whether each file already has bytes
  /// sitting in the phone's staging cache (partial or complete) — e.g. from
  /// an earlier session, or after re-adding a folder mid-import. Runs
  /// independently of (and faster than) the server _verify() pass so it
  /// doesn't wait on the network.
  Future<void> _checkLocalCache() async {
    final staging = ref.read(copypartyStagingProvider);
    final files = widget.session.uploadSets.expand((s) => s.files).toList();
    // Throttle rebuilds for a large batch — this is a fast local disk check,
    // but a rebuild per file would still jank a many-hundred-file import.
    final throttle = Stopwatch()..start();
    for (var i = 0; i < files.length; i++) {
      if (_disposed) {
        return;
      }
      final f = files[i];
      try {
        f.stagedBytesOnPhone = await staging.stagedBytesFor(f.localPath);
      } catch (_) {
        f.stagedBytesOnPhone = 0;
      }
      final isLast = i == files.length - 1;
      if (mounted && (isLast || throttle.elapsedMilliseconds >= 200)) {
        throttle.reset();
        setState(() {});
      }
    }
  }

  /// True when live verification says a file with this name AND size is already
  /// on the server (hash not necessarily checked).
  static bool _looksPresent(UploadFile f) {
    final v = f.verification;
    return v != null &&
        v.filenamePresent == VerifyState.yes &&
        v.sizeMatches == VerifyState.yes &&
        v.partialExists != VerifyState.yes;
  }

  /// Lazily verify all files against the server (FB3/FB4): one folder listing
  /// for name/size/partial, then a background per-file Immich-by-checksum pass.
  /// On a network failure, surfaces an offline state + Refresh.
  Future<void> _verify() async {
    if (_verifying) {
      return;
    }
    // Invalidate any background Immich pass still running from a prior _verify.
    final generation = ++_verifyGeneration;
    setState(() {
      _verifying = true;
      _verifyFailed = false;
    });
    final config = ref.read(appConfigProvider).copyparty;
    final uploader = ref.read(copypartyUploaderProvider);
    final files = widget.session.uploadSets.expand((s) => s.files).toList();
    final rootDir = widget.session.directoryPath;
    // Each file's expected server folder — the mirrored sub-path when "recreate
    // folder structure" is on, else the flat base. Verifying against the base
    // when a file was uploaded into a subfolder wrongly reports it "missing".
    String targetFolder(UploadFile f) =>
        _autoFolderPathFor(f) ??
        (config.recreateFolderStructure
            ? mirroredUploadPath(config.uploadPath, rootDir, f.localPath)
            : config.uploadPath);
    String password = '';
    try {
      password = await ref.read(copypartyPasswordProvider.future);
    } catch (_) {}

    try {
      // List each distinct target folder once, then match files to their folder.
      final folders = files.map(targetFolder).toSet();
      final listings = <String, Map<String, int>>{};
      for (final folder in folders) {
        try {
          listings[folder] = await uploader.listUploadFolder(config.hostUrl, folder, password);
        } on CopypartyUploadException {
          // A folder-level HTTP error (e.g. this target folder doesn't exist on
          // the server yet) means "no files here", NOT that copyparty is
          // unreachable. Treat it as empty so the files show as not-present and
          // upload normally — only a genuine CONNECTION failure (which is not a
          // CopypartyUploadException) trips the offline banner below.
          listings[folder] = const <String, int>{};
        }
      }
      for (final f in files) {
        f.verification = CopypartyUploaderService.verificationFromListing(
          listings[targetFolder(f)] ?? const {},
          f.filename,
          f.sizeBytes,
          immichApplicable: CopypartyFilePairer.isNativeImmichFilename(f.filename),
        );
      }
      // A file already on the server (by name+size) might still have no local
      // Pending Cleanup record — e.g. it was put there outside this app, or a
      // previous import's receipt was already cleaned up. Surface that so the
      // user can choose to add it (tick it) and let the normal pipeline write
      // a receipt for it (fast — the handshake finds it fully confirmed and
      // skips the byte transfer entirely).
      final receiptRepo = ref.read(copypartyReceiptRepositoryProvider);
      for (final f in files.where(_looksPresent)) {
        try {
          f.existingReceipt = await receiptRepo.findByLocalPath(f.localPath);
        } catch (_) {}
      }
      if (!mounted) {
        return;
      }
      setState(() {
        _verifying = false;
        if (!_userTouched) {
          _selectedPaths = files.where((f) => !_looksPresent(f)).map((f) => f.localPath).toSet();
        }
      });
    } catch (_) {
      if (!mounted) {
        return;
      }
      setState(() {
        _verifying = false;
        _verifyFailed = true;
      });
      return;
    }

    // Background Immich-by-checksum pass for native-Immich files (FB4); rows
    // update as each completes. Skipped if the listing failed above.
    final api = ref.read(apiServiceProvider).assetsApi;
    final staging = ref.read(copypartyStagingProvider);
    final receiptRepo = ref.read(copypartyReceiptRepositoryProvider);
    for (final f in files) {
      // Bail immediately if disposed or a newer _verify run superseded us — do
      // NOT start hashing the next (possibly multi-GB) file.
      if (_disposed || generation != _verifyGeneration) {
        return;
      }
      if (!CopypartyFilePairer.isNativeImmichFilename(f.filename)) {
        continue;
      }
      try {
        // A staged copy can already exist here (e.g. resuming a prior partial
        // session) — prefer it over the card path for the same reason as the
        // cleanup/completion-screen checks: byte-identical, faster, and
        // doesn't require the card.
        // A file uploaded before with its checksum saved (and unchanged on the card) needs no read.
        String? savedSha1;
        try {
          final receipt = await receiptRepo.findByLocalPath(f.localPath);
          if (receipt != null && receipt.sha1Base64 != null) {
            final st = FileStat.statSync(f.localPath);
            if (SavedHashVerifier.savedFor(receipt, st) != null) {
              savedSha1 = receipt.sha1Base64;
            }
          }
        } catch (_) {}
        final staged = savedSha1 == null ? await staging.findValidStaged(f.localPath) : null;
        final id = savedSha1 != null
            ? await immichAssetIdBySha1(api, savedSha1, f.localPath)
            : await immichAssetIdByChecksum(api, staged?.path ?? f.localPath);
        // Re-check after the await: the user may have left or refreshed while
        // this file was hashing. Don't mutate shared state for a stale run.
        if (_disposed || generation != _verifyGeneration) {
          return;
        }
        f.verification = (f.verification ?? const ServerFileVerification()).copyWith(
          immich: id != null ? VerifyState.yes : VerifyState.no,
          immichApplicable: true,
        );
        // Item 2: if Immich already has this file, there's no point re-uploading
        // to Immich — default its destination to "CP only" (unless the user has
        // already picked one for it).
        if (id != null && !_destinationOverrides.containsKey(f.localPath)) {
          _destinationOverrides[f.localPath] = UploadDestination.copypartyOnly;
        }
        if (mounted) {
          setState(() {});
        }
      } catch (_) {}
    }
  }

  Set<String> _allPaths(List<UploadSet> sets) => sets.expand((s) => s.files).map((f) => f.localPath).toSet();

  void _toggleAll(bool select) {
    setState(() {
      _userTouched = true;
      _selectedPaths = select ? _allPaths(widget.session.uploadSets) : {};
    });
  }

  void _toggleGroup(UploadSet set, bool select) {
    setState(() {
      _userTouched = true;
      for (final f in set.files) {
        if (select) {
          _selectedPaths.add(f.localPath);
        } else {
          _selectedPaths.remove(f.localPath);
        }
      }
    });
  }

  void _toggleFile(String path, bool select) {
    setState(() {
      _userTouched = true;
      if (select) {
        _selectedPaths.add(path);
      } else {
        _selectedPaths.remove(path);
      }
    });
  }

  void _setDestination(String path, UploadDestination dest) {
    setState(() => _destinationOverrides[path] = dest);
  }

  // batch3 item 24: expand/collapse all groups. Bumping the generation renews
  // each ExpansionTile's key so `initiallyExpanded` is re-applied.
  bool _expandAll = false;
  int _expandGen = 0;

  void _setExpandAll(bool v) {
    setState(() {
      _expandAll = v;
      _expandGen++;
    });
  }

  /// batch3 item 21: set the destination for EVERY file at once. Non-Immich-
  /// native files (e.g. .OSV/.LRV) can't go to Immich, so "Both"/"Immich"
  /// applies to native files only and the rest stay CP-only.
  void _setDestinationForAll(UploadDestination dest) {
    setState(() {
      for (final set in widget.session.uploadSets) {
        for (final f in set.files) {
          _destinationOverrides[f.localPath] = (dest != UploadDestination.copypartyOnly && !f.isNativeImmichFile)
              ? UploadDestination.copypartyOnly
              : dest;
        }
      }
    });
  }

  /// The destination "Send all to" currently stands at: the one shared by every Immich-capable file
  /// (ticked ones, or all when none is ticked); other files are always copyparty only. Null when mixed.
  UploadDestination? _currentDestinationForAll() {
    final all = widget.session.uploadSets.expand((s) => s.files).toList();
    final ticked = all.where((f) => _selectedPaths.contains(f.localPath)).toList();
    final pool = (ticked.isEmpty ? all : ticked).where((f) => f.isNativeImmichFile).map(_destinationFor).toSet();
    if (pool.isEmpty) {
      return UploadDestination.copypartyOnly;
    }
    return pool.length == 1 ? pool.first : null;
  }

  Widget _destAllButton(BuildContext context, String label, UploadDestination dest) {
    final active = _currentDestinationForAll() == dest;
    const style = ButtonStyle(
      visualDensity: VisualDensity.compact,
      padding: WidgetStatePropertyAll(EdgeInsets.symmetric(horizontal: 10)),
      minimumSize: WidgetStatePropertyAll(Size(0, 32)),
    );
    return Padding(
      padding: const EdgeInsets.only(right: 4),
      child: active
          ? FilledButton.tonalIcon(
              style: style,
              onPressed: () => _setDestinationForAll(dest),
              icon: const Icon(Icons.check_rounded, size: 16),
              label: Text(label),
            )
          : TextButton(style: style, onPressed: () => _setDestinationForAll(dest), child: Text(label)),
    );
  }

  UploadDestination _destinationFor(UploadFile file) => _destinationOverrides[file.localPath] ?? file.destination;

  void _applyDestinations() {
    final deleteOriginals = _deleteOriginals ?? ref.read(appConfigProvider).copyparty.autoDeleteAfterVerify;
    for (final set in widget.session.uploadSets) {
      for (final file in set.files) {
        file.deleteOriginalOverride = deleteOriginals;
        final override = _destinationOverrides[file.localPath];
        if (override != null) {
          file.destination = override;
        }
      }
    }
  }

  Future<void> _runVerificationSelfTest() async {
    final paths = _selectedPaths.toList();
    if (paths.isEmpty) {
      return;
    }
    unawaited(
      showDialog<void>(
        context: context,
        barrierDismissible: false,
        builder: (_) => const AlertDialog(
          content: Row(
            children: [
              SizedBox(width: 22, height: 22, child: CircularProgressIndicator(strokeWidth: 2)),
              SizedBox(width: 18),
              Expanded(child: Text('Verifying selected files…')),
            ],
          ),
        ),
      ),
    );
    List<String> lines;
    try {
      lines = await ref.read(importSessionProvider.notifier).runVerificationSelfTest(paths);
    } catch (e) {
      lines = ['error: $e'];
    }
    if (!mounted) {
      return;
    }
    Navigator.of(context).pop(); // close progress
    await showDialog<void>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Verification self-test'),
        content: SizedBox(
          width: double.maxFinite,
          child: SingleChildScrollView(
            child: SelectableText(
              lines.isEmpty ? 'No results.' : lines.join('\n\n'),
              style: const TextStyle(fontFamily: 'monospace', fontSize: 12),
            ),
          ),
        ),
        actions: [
          TextButton(
            onPressed: () async {
              final path = await ref.read(copypartyLoggerProvider).flush();
              if (!ctx.mounted) {
                return;
              }
              final box = ctx.findRenderObject() as RenderBox?;
              await Share.shareXFiles(
                [XFile(path)],
                subject: 'Copyparty verification self-test',
                sharePositionOrigin: box != null ? box.localToGlobal(Offset.zero) & box.size : null,
              );
            },
            child: const Text('Share log'),
          ),
          FilledButton(onPressed: () => Navigator.pop(ctx), child: const Text('Close')),
        ],
      ),
    );
  }

  Future<void> _runSelfTest() async {
    final paths = _selectedPaths.toList();
    if (paths.isEmpty) {
      return;
    }

    final go = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Upload self-test'),
        content: Text(
          'This uploads each of the ${paths.length} selected '
          'file${paths.length == 1 ? '' : 's'} to copyparty several times under '
          'controlled variations:\n\n'
          '• original name + content\n'
          '• renamed (same content)\n'
          '• new name + changed content (brand-new identity)\n'
          '• new content into a fresh subfolder\n\n'
          'It records the server identity (wark) and whether each attempt '
          'completes, so the cause of failures can be seen directly. This may '
          'take a few minutes and uses bandwidth. Continue?',
        ),
        actions: [
          TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('Cancel')),
          FilledButton(onPressed: () => Navigator.pop(ctx, true), child: const Text('Run test')),
        ],
      ),
    );
    if (go != true || !mounted) {
      return;
    }

    unawaited(
      showDialog<void>(
        context: context,
        barrierDismissible: false,
        builder: (_) => const AlertDialog(
          content: Row(
            children: [
              SizedBox(width: 22, height: 22, child: CircularProgressIndicator(strokeWidth: 2)),
              SizedBox(width: 18),
              Expanded(child: Text('Running upload self-test…')),
            ],
          ),
        ),
      ),
    );

    List<UploadAttemptResult> results;
    try {
      results = await ref.read(importSessionProvider.notifier).runSelfTest(paths);
    } catch (e) {
      results = [];
      if (mounted) {
        Navigator.of(context).pop(); // close progress
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text('Self-test error: $e')));
      }
      return;
    }
    if (!mounted) {
      return;
    }
    Navigator.of(context).pop(); // close progress

    await showDialog<void>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Self-test results'),
        content: SizedBox(
          width: double.maxFinite,
          child: SingleChildScrollView(
            child: SelectableText(
              results.isEmpty ? 'No results.' : results.map((r) => r.summaryLine).join('\n\n'),
              style: const TextStyle(fontFamily: 'monospace', fontSize: 12),
            ),
          ),
        ),
        actions: [
          TextButton(
            onPressed: () async {
              final logger = ref.read(copypartyLoggerProvider);
              final path = await logger.flush();
              if (!ctx.mounted) {
                return;
              }
              final box = ctx.findRenderObject() as RenderBox?;
              await Share.shareXFiles(
                [XFile(path)],
                subject: 'Copyparty self-test log',
                sharePositionOrigin: box != null ? box.localToGlobal(Offset.zero) & box.size : null,
              );
            },
            child: const Text('Share log'),
          ),
          FilledButton(onPressed: () => Navigator.pop(ctx), child: const Text('Close')),
        ],
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    // Mirror the upload order in the picker: when "upload smallest first" is on,
    // show groups sorted by total size (a sorted copy — session order untouched).
    final sortSmallest = ref.watch(appConfigProvider.select((c) => c.copyparty.sortSmallestFirst));
    final debugMode = ref.watch(appConfigProvider.select((c) => c.copyparty.debugMode));
    final sets = sortSmallest
        ? (List<UploadSet>.of(widget.session.uploadSets)..sort((a, b) => a.totalBytes.compareTo(b.totalBytes)))
        : widget.session.uploadSets;

    if (sets.isEmpty) {
      return Center(
        child: Column(
          mainAxisAlignment: MainAxisAlignment.center,
          children: [
            Icon(Icons.folder_off_outlined, size: 64, color: context.colorScheme.onSurface.withValues(alpha: 0.4)),
            const SizedBox(height: 16),
            const Text('No matching files found'),
            const SizedBox(height: 8),
            Text(
              'No files with the configured trigger extensions were found.\n'
              'Check your trigger extensions in Copyparty settings.',
              textAlign: TextAlign.center,
              style: context.textTheme.bodySmall,
            ),
            const SizedBox(height: 24),
            OutlinedButton(
              onPressed: () => ref.read(importSessionProvider.notifier).reset(),
              child: const Text('Try Again'),
            ),
          ],
        ),
      );
    }

    final allFiles = sets.expand((s) => s.files).toList();
    final totalFiles = allFiles.length;
    final selectedFiles = allFiles.where((f) => _selectedPaths.contains(f.localPath)).toList();
    final selectedCount = selectedFiles.length;
    final selectedBytes = selectedFiles.fold<int>(0, (s, f) => s + f.sizeBytes);
    final allSelected = selectedCount == totalFiles;
    // Item 3: destination breakdown, shown inline only when the selection isn't
    // uniformly "Both" (no point otherwise). Kept on the same header line.
    final cpCount = selectedFiles.where((f) => _destinationFor(f) != UploadDestination.immichNative).length;
    final immichCount = selectedFiles.where((f) => _destinationFor(f) != UploadDestination.copypartyOnly).length;
    final allBoth =
        selectedFiles.isNotEmpty && selectedFiles.every((f) => _destinationFor(f) == UploadDestination.both);

    return Column(
      children: [
        Container(
          color: context.colorScheme.surfaceContainer,
          padding: const EdgeInsets.fromLTRB(16, 8, 8, 8),
          child: Row(
            children: [
              const Icon(Icons.file_copy_outlined, size: 20),
              const SizedBox(width: 8),
              Expanded(
                child: Text(
                  '$selectedCount / $totalFiles files '
                  '(${formatHumanReadableBytes(selectedBytes, 1)})'
                  '${allBoth ? '' : '  ·  CP $cpCount · Immich $immichCount'}',
                  style: context.textTheme.bodyMedium?.copyWith(fontWeight: FontWeight.w500),
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                ),
              ),
              TextButton(
                onPressed: () => _toggleAll(!allSelected),
                child: Text(allSelected ? 'Deselect All' : 'Select All'),
              ),
            ],
          ),
        ),
        // batch3 items 21+24: destination-for-all quick actions + expand/collapse all.
        Container(
          color: context.colorScheme.surfaceContainer,
          padding: const EdgeInsets.fromLTRB(16, 0, 8, 4),
          child: Row(
            children: [
              Text('Send all to:', style: context.textTheme.labelMedium),
              const SizedBox(width: 4),
              _destAllButton(context, 'CP only', UploadDestination.copypartyOnly),
              _destAllButton(context, 'Both', UploadDestination.both),
              _destAllButton(context, 'Immich', UploadDestination.immichNative),
              const Spacer(),
              IconButton(
                tooltip: 'Collapse all',
                visualDensity: VisualDensity.compact,
                icon: const Icon(Icons.unfold_less_rounded, size: 20),
                onPressed: () => _setExpandAll(false),
              ),
              IconButton(
                tooltip: 'Expand all',
                visualDensity: VisualDensity.compact,
                icon: const Icon(Icons.unfold_more_rounded, size: 20),
                onPressed: () => _setExpandAll(true),
              ),
            ],
          ),
        ),
        // FB3/FB4: lazy verify status banner — checking / offline + Refresh.
        if (_verifying)
          Container(
            width: double.infinity,
            padding: const EdgeInsets.fromLTRB(16, 8, 16, 8),
            child: Row(
              children: [
                const SizedBox(width: 14, height: 14, child: CircularProgressIndicator(strokeWidth: 2)),
                const SizedBox(width: 10),
                Text('Checking server…', style: context.textTheme.bodySmall),
              ],
            ),
          )
        else if (_verifyFailed)
          Container(
            margin: const EdgeInsets.fromLTRB(12, 8, 12, 0),
            padding: const EdgeInsets.fromLTRB(12, 6, 6, 6),
            decoration: BoxDecoration(
              color: context.colorScheme.errorContainer,
              borderRadius: BorderRadius.circular(8),
            ),
            child: Row(
              children: [
                Icon(Icons.cloud_off_rounded, size: 18, color: context.colorScheme.onErrorContainer),
                const SizedBox(width: 8),
                Expanded(
                  child: Text(
                    'Couldn\'t reach copyparty — upload status unknown.',
                    style: context.textTheme.bodySmall?.copyWith(color: context.colorScheme.onErrorContainer),
                  ),
                ),
                TextButton(onPressed: _verify, child: const Text('Refresh')),
              ],
            ),
          ),
        Builder(
          builder: (ctx) {
            final alreadyPresent = sets.expand((s) => s.files).where(_OptionsStepState._looksPresent).toList();
            if (alreadyPresent.isEmpty) {
              return const SizedBox.shrink();
            }
            // Present on the server but with no active Pending Cleanup record —
            // e.g. put there outside this app, or an old receipt was already
            // cleaned up. "Adding" one just ticks it: the normal pipeline will
            // hash it, find it fully confirmed at the handshake (no bytes to
            // transfer), and write the receipt exactly like any other upload.
            final untracked = alreadyPresent.where((f) => !f.alreadyUploaded).toList();
            return Container(
              margin: const EdgeInsets.fromLTRB(12, 8, 12, 0),
              padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
              decoration: BoxDecoration(
                color: ctx.colorScheme.secondaryContainer,
                borderRadius: BorderRadius.circular(8),
              ),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    children: [
                      Icon(Icons.check_circle_outline, size: 16, color: ctx.colorScheme.onSecondaryContainer),
                      const SizedBox(width: 8),
                      Expanded(
                        child: Text(
                          '${alreadyPresent.length} file${alreadyPresent.length == 1 ? '' : 's'} already on the '
                          'server by name+size (hash not checked) — unchecked by default.',
                          style: ctx.textTheme.bodySmall?.copyWith(color: ctx.colorScheme.onSecondaryContainer),
                        ),
                      ),
                    ],
                  ),
                  if (untracked.isNotEmpty)
                    Padding(
                      padding: const EdgeInsets.only(top: 4, left: 24),
                      child: Row(
                        children: [
                          Expanded(
                            child: Text(
                              '${untracked.length} of those aren\'t tracked in Pending Cleanup.',
                              style: ctx.textTheme.bodySmall?.copyWith(color: ctx.colorScheme.onSecondaryContainer),
                            ),
                          ),
                          TextButton(
                            onPressed: () => setState(() {
                              _userTouched = true;
                              for (final f in untracked) {
                                _selectedPaths.add(f.localPath);
                              }
                            }),
                            child: Text('Add all ${untracked.length}'),
                          ),
                        ],
                      ),
                    ),
                ],
              ),
            );
          },
        ),
        Expanded(
          child: ListView.builder(
            itemCount: sets.length,
            itemBuilder: (ctx, i) => _SelectableUploadSetTile(
              set: sets[i],
              rootPath: widget.session.directoryPath,
              selectedPaths: _selectedPaths,
              getDestination: _destinationFor,
              onToggleGroup: (select) => _toggleGroup(sets[i], select),
              onToggleFile: _toggleFile,
              onDestinationChange: _setDestination,
              expansionKey: ValueKey('${sets[i].id}-$_expandGen'),
              initiallyExpanded: _expandAll,
              destFolder: _effectivePlan?.folderBySet[sets[i].id],
            ),
          ),
        ),
        SafeArea(
          child: Padding(
            padding: const EdgeInsets.all(16.0),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              children: [
                if (widget.session.leftOutNote != null) _LeftOutNote(text: widget.session.leftOutNote!),
                // Q1: show where these files will be uploaded before starting.
                _DestinationBanner(
                  planning: _planningFolders,
                  plan: _folderPlan,
                  renames: _folderRenames,
                  onRename: _renameFolder,
                  onPick: _pickFolderName,
                ),
                _DeleteOriginalsSwitch(value: _deleteOriginals, onChanged: (v) => setState(() => _deleteOriginals = v)),
                SizedBox(
                  width: double.infinity,
                  child: FilledButton.icon(
                    onPressed: selectedCount > 0 && !_planningFolders
                        ? () {
                            _applyFolders();
                            _applyDestinations();
                            unawaited(
                              ref
                                  .read(importSessionProvider.notifier)
                                  .startUpload(selectedFilePaths: Set.of(_selectedPaths)),
                            );
                          }
                        : null,
                    icon: const Icon(Icons.upload_rounded),
                    label: Text('Upload $selectedCount file${selectedCount == 1 ? '' : 's'}'),
                    style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(52)),
                  ),
                ),
                // Self-test/diagnostic actions only when debug mode is on. (item 5)
                // Captions stay on-screen (not just in a dialog after tapping) so
                // it's obvious what each one does without having to remember.
                if (debugMode) ...[
                  const SizedBox(height: 12),
                  Text(
                    'Uploads each selected file several times under controlled '
                    'variations (renamed, new content, new folder) and reports '
                    'the server identity (wark) for each — a protocol diagnostic '
                    'for dedup/identity bugs, not a normal upload.',
                    style: context.textTheme.bodySmall?.copyWith(color: context.colorScheme.onSurfaceVariant),
                  ),
                  const SizedBox(height: 4),
                  SizedBox(
                    width: double.infinity,
                    child: OutlinedButton.icon(
                      onPressed: selectedCount > 0 ? _runSelfTest : null,
                      icon: const Icon(Icons.science_outlined),
                      label: const Text('Run upload self-test (diagnostics)'),
                    ),
                  ),
                  const SizedBox(height: 12),
                  Text(
                    'Re-runs the SAME name/size/hash/Immich checks the delete '
                    'flow uses against the server, right now, and prints the raw '
                    'result — for checking why a file is (or isn\'t) considered '
                    'safe to delete. Read-only, nothing is uploaded or deleted.',
                    style: context.textTheme.bodySmall?.copyWith(color: context.colorScheme.onSurfaceVariant),
                  ),
                  const SizedBox(height: 4),
                  SizedBox(
                    width: double.infinity,
                    child: TextButton.icon(
                      onPressed: selectedCount > 0 ? _runVerificationSelfTest : null,
                      icon: const Icon(Icons.fact_check_outlined, size: 18),
                      label: const Text('Run verification self-test'),
                    ),
                  ),
                ],
              ],
            ),
          ),
        ),
      ],
    );
  }
}

class _SelectableUploadSetTile extends StatelessWidget {
  final UploadSet set;
  final String? rootPath;
  final Set<String> selectedPaths;
  final UploadDestination Function(UploadFile) getDestination;
  final void Function(bool) onToggleGroup;
  final void Function(String, bool) onToggleFile;
  final void Function(String, UploadDestination) onDestinationChange;
  // batch3 item 24: a renewed key re-applies initiallyExpanded (expand/collapse all).
  final Key? expansionKey;
  final bool initiallyExpanded;

  /// The automatic destination folder for this group (shown under the source folder), or null.
  final String? destFolder;

  const _SelectableUploadSetTile({
    required this.set,
    required this.rootPath,
    required this.selectedPaths,
    required this.getDestination,
    required this.onToggleGroup,
    required this.onToggleFile,
    required this.onDestinationChange,
    this.expansionKey,
    this.initiallyExpanded = false,
    this.destFolder,
  });

  Widget _destLine(BuildContext context, String folder) => Row(
    children: [
      Icon(Icons.subdirectory_arrow_right_rounded, size: 14, color: context.colorScheme.primary),
      const SizedBox(width: 4),
      Flexible(
        child: Text(
          '/$folder',
          style: context.textTheme.bodySmall?.copyWith(color: context.colorScheme.primary, fontWeight: FontWeight.w600),
          overflow: TextOverflow.ellipsis,
        ),
      ),
    ],
  );

  Widget _relPathLine(BuildContext context, String relPath) => Text(
    relPath,
    style: context.textTheme.bodySmall?.copyWith(
      color: context.colorScheme.onSurface.withValues(alpha: 0.5),
      fontFamily: 'monospace',
    ),
    overflow: TextOverflow.ellipsis,
  );

  @override
  Widget build(BuildContext context) {
    final relPath = _relPathUtil(rootPath, set.directoryPath);
    final total = set.files.length;

    // Item 2: a single-file "group" is just that file — render it directly with
    // its status chips visible, so there's nothing to expand.
    if (total == 1) {
      final f = set.files.first;
      return Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          if (relPath.isNotEmpty)
            Padding(padding: const EdgeInsets.only(left: 16, top: 6), child: _relPathLine(context, relPath)),
          if (destFolder != null)
            Padding(padding: const EdgeInsets.only(left: 16, top: 2), child: _destLine(context, destFolder!)),
          _SelectableFileTile(
            file: f,
            selected: selectedPaths.contains(f.localPath),
            destination: getDestination(f),
            onToggle: (v) => onToggleFile(f.localPath, v),
            onDestinationChange: (d) => onDestinationChange(f.localPath, d),
          ),
        ],
      );
    }

    final filesSelected = set.files.where((f) => selectedPaths.contains(f.localPath)).length;
    final bool? groupChecked = filesSelected == 0 ? false : (filesSelected == total ? true : null);

    return ExpansionTile(
      key: expansionKey,
      initiallyExpanded: initiallyExpanded,
      leading: Checkbox(tristate: true, value: groupChecked, onChanged: (v) => onToggleGroup(v == true)),
      // Item 3: show the file count right in the group entry.
      title: Text('${set.displayName}  ·  $total files'),
      subtitle: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          if (relPath.isNotEmpty) _relPathLine(context, relPath),
          if (destFolder != null) _destLine(context, destFolder!),
          Text(formatHumanReadableBytes(set.totalBytes, 1)),
          // Item 1: rolled-up status so it's visible without expanding.
          _GroupSummary(set: set),
        ],
      ),
      children: set.files
          .map(
            (f) => _SelectableFileTile(
              file: f,
              selected: selectedPaths.contains(f.localPath),
              destination: getDestination(f),
              onToggle: (v) => onToggleFile(f.localPath, v),
              onDestinationChange: (d) => onDestinationChange(f.localPath, d),
            ),
          )
          .toList(),
    );
  }
}

/// Item 1: a compact roll-up of the group's per-file verification — e.g.
/// "name 1/2 · size 2/2 · Immich 2/2" — shown on the collapsed group header so
/// mixed states are visible without expanding.
class _GroupSummary extends StatelessWidget {
  final UploadSet set;
  const _GroupSummary({required this.set});

  @override
  Widget build(BuildContext context) {
    final files = set.files;
    if (files.every((f) => f.verification == null)) {
      return Padding(
        padding: const EdgeInsets.only(top: 4),
        child: Text(
          'checking server…',
          style: context.textTheme.labelSmall?.copyWith(color: context.colorScheme.onSurfaceVariant),
        ),
      );
    }
    // name & size are determined together by the folder listing, so use the
    // count of listing-checked files as the shared denominator (item 1: size
    // must never show a smaller denominator than name). Immich fills in async,
    // so it keeps a "known" denominator that hides the chip until resolved.
    final checked = files.where((f) => f.verification != null).toList();
    final n = checked.length;
    final nameYes = checked.where((f) => f.verification!.filenamePresent == VerifyState.yes).length;
    final sizeYes = checked.where((f) => f.verification!.sizeMatches == VerifyState.yes).length;
    final partial = files.where((f) => f.verification?.partialExists == VerifyState.yes).length;
    final immichApplicable = files.where((f) => f.verification?.immichApplicable ?? false).toList();

    return Padding(
      padding: const EdgeInsets.only(top: 4),
      child: Wrap(
        spacing: 10,
        runSpacing: 2,
        children: [
          if (n > 0) _countChip(context, 'name', nameYes, n),
          if (n > 0) _countChip(context, 'size', sizeYes, n),
          if (partial > 0)
            _rawChip(context, 'partial $partial/${files.length}', context.colorScheme.error, Icons.error_outline),
          _axisChip(context, 'Immich', immichApplicable, (v) => v.immich),
        ].whereType<Widget>().toList(),
      ),
    );
  }

  Widget _countChip(BuildContext context, String label, int yes, int total) {
    final full = yes == total;
    final none = yes == 0;
    final color = full ? Colors.green.shade600 : (none ? context.colorScheme.error : Colors.orange.shade700);
    final icon = full ? Icons.check_circle : (none ? Icons.cancel : Icons.adjust);
    return _rawChip(context, '$label $yes/$total', color, icon);
  }

  /// Rolls up one axis over [pool], counting only files whose state is KNOWN
  /// (verification present and not `unknown`). Returns null when nothing is
  /// known yet, so the chip is omitted rather than showing a misleading 0/N.
  Widget? _axisChip(
    BuildContext context,
    String label,
    List<UploadFile> pool,
    VerifyState Function(ServerFileVerification v) get,
  ) {
    final known = pool.where((f) => f.verification != null && get(f.verification!) != VerifyState.unknown).toList();
    if (known.isEmpty) {
      // Applicable files exist but none resolved yet (checksum pass pending or
      // interrupted) — show a neutral pending chip instead of NOTHING, so a
      // group with a valid Immich file always surfaces the axis. (item 23)
      if (pool.isNotEmpty) {
        return _rawChip(context, '$label ?', context.colorScheme.onSurfaceVariant, Icons.help_outline);
      }
      return null;
    }
    final yes = known.where((f) => get(f.verification!) == VerifyState.yes).length;
    final total = known.length;
    final full = yes == total;
    final none = yes == 0;
    // none here means every KNOWN file is genuinely "no" → error, not grey.
    final color = full ? Colors.green.shade600 : (none ? context.colorScheme.error : Colors.orange.shade700);
    final icon = full ? Icons.check_circle : (none ? Icons.cancel : Icons.adjust);
    return _rawChip(context, '$label $yes/$total', color, icon);
  }

  Widget _rawChip(BuildContext context, String label, Color color, IconData icon) => Row(
    mainAxisSize: MainAxisSize.min,
    children: [
      Icon(icon, size: 12, color: color),
      const SizedBox(width: 3),
      Text(label, style: context.textTheme.labelSmall?.copyWith(color: color)),
    ],
  );
}

class _SelectableFileTile extends StatelessWidget {
  final UploadFile file;
  final bool selected;
  final UploadDestination destination;
  final void Function(bool) onToggle;
  final void Function(UploadDestination) onDestinationChange;

  const _SelectableFileTile({
    required this.file,
    required this.selected,
    required this.destination,
    required this.onToggle,
    required this.onDestinationChange,
  });

  @override
  Widget build(BuildContext context) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        ListTile(
          contentPadding: const EdgeInsets.only(left: 16, right: 16),
          leading: Checkbox(value: selected, onChanged: (v) => onToggle(v ?? false)),
          title: Text(file.filename, style: context.textTheme.bodyMedium),
          subtitle: Text(formatHumanReadableBytes(file.sizeBytes, 1), style: context.textTheme.bodySmall),
          trailing: file.isTriggerFile ? Icon(Icons.star_rounded, color: context.primaryColor, size: 20) : null,
          dense: true,
        ),
        // Purely local (no network) — independent of and usually faster than
        // the server verify pass below, so it can show up first. Only worth
        // surfacing when there's actually something cached; every other file
        // showing "not cached" would be pure noise.
        if ((file.stagedBytesOnPhone ?? 0) > 0)
          Padding(
            padding: const EdgeInsets.only(left: 72, bottom: 4),
            child: _CachedOnPhoneChip(cachedBytes: file.stagedBytesOnPhone!, totalBytes: file.sizeBytes),
          ),
        // Live server state (Issue 3): name/size from copyparty, NOT a stored
        // receipt. Hash is honestly shown as unchecked until upload/verify.
        if (file.verification != null)
          Padding(
            padding: const EdgeInsets.only(left: 72, bottom: 6),
            child: _LiveChips(
              v: file.verification!,
              trackedInCleanup: _OptionsStepState._looksPresent(file) ? file.alreadyUploaded : null,
            ),
          ),
        // Destination selector — only for files Immich handles natively
        if (file.isNativeImmichFile && selected)
          Padding(
            padding: const EdgeInsets.only(left: 56, right: 16, bottom: 8),
            child: SegmentedButton<UploadDestination>(
              showSelectedIcon: false,
              style: SegmentedButton.styleFrom(
                textStyle: context.textTheme.labelSmall,
                visualDensity: VisualDensity.compact,
              ),
              segments: const [
                ButtonSegment(
                  value: UploadDestination.copypartyOnly,
                  label: Text('CP only'),
                  icon: Icon(Icons.cloud_upload_outlined, size: 14),
                ),
                ButtonSegment(
                  value: UploadDestination.both,
                  label: Text('Both'),
                  icon: Icon(Icons.sync_alt_rounded, size: 14),
                ),
                ButtonSegment(
                  value: UploadDestination.immichNative,
                  label: Text('Immich only'),
                  icon: Icon(Icons.photo_library_outlined, size: 14),
                ),
              ],
              selected: {destination},
              onSelectionChanged: (s) => onDestinationChange(s.first),
            ),
          ),
      ],
    );
  }
}

/// "Already cached on phone" — a purely local disk fact (partial or complete
/// staged copy from an earlier session), shown independent of server state so
/// re-adding a folder honestly reflects what doesn't need a fresh USB read.
class _CachedOnPhoneChip extends StatelessWidget {
  final int cachedBytes;
  final int totalBytes;
  const _CachedOnPhoneChip({required this.cachedBytes, required this.totalBytes});

  @override
  Widget build(BuildContext context) {
    final complete = totalBytes > 0 && cachedBytes >= totalBytes;
    final color = complete ? Colors.green.shade600 : Colors.orange.shade700;
    final cachedStr = formatHumanReadableBytes(cachedBytes, 1);
    final totalStr = formatHumanReadableBytes(totalBytes, 1);
    final label = complete ? 'cached on phone' : 'partially cached on phone ($cachedStr of $totalStr)';
    return Row(
      mainAxisSize: MainAxisSize.min,
      children: [
        Icon(Icons.phonelink_ring_rounded, size: 12, color: color),
        const SizedBox(width: 3),
        Flexible(
          child: Text(label, style: context.textTheme.labelSmall?.copyWith(color: color)),
        ),
      ],
    );
  }
}

/// Compact live name/size/partial chips + honest "hash not checked" for the
/// import picker (Issue 3/4). Mirrors the cleanup-page evidence model.
class _LiveChips extends StatelessWidget {
  final ServerFileVerification v;
  // Only meaningful (non-null) when the file already looks present on the
  // server: whether it has an active Pending Cleanup record. Lets the user
  // spot files that are duplicated server-side but not yet tracked for
  // cleanup — e.g. uploaded outside this app — and choose to add them.
  final bool? trackedInCleanup;
  const _LiveChips({required this.v, this.trackedInCleanup});

  Widget _chip(BuildContext context, IconData icon, Color color, String label) => Row(
    mainAxisSize: MainAxisSize.min,
    children: [
      Icon(icon, size: 12, color: color),
      const SizedBox(width: 3),
      Text(label, style: context.textTheme.labelSmall?.copyWith(color: color)),
    ],
  );

  Widget _state(BuildContext context, String label, VerifyState s) {
    final (icon, color) = switch (s) {
      VerifyState.yes => (Icons.check_circle, Colors.green.shade600),
      VerifyState.no => (Icons.cancel, context.colorScheme.error),
      VerifyState.unknown => (Icons.help_outline, context.colorScheme.onSurfaceVariant),
    };
    return _chip(context, icon, color, label);
  }

  @override
  Widget build(BuildContext context) {
    final grey = context.colorScheme.onSurfaceVariant;
    return Wrap(
      spacing: 8,
      runSpacing: 4,
      crossAxisAlignment: WrapCrossAlignment.center,
      children: [
        _state(context, 'name', v.filenamePresent),
        _state(context, 'size', v.sizeMatches),
        if (v.looksLikeStrayPartial)
          // Complete file + a .partial: copyparty left a duplicate behind (not a failed upload).
          _chip(context, Icons.warning_amber_rounded, Colors.amber.shade700, 'duplicate partial')
        else if (v.partialExists == VerifyState.yes)
          _chip(context, Icons.cancel, context.colorScheme.error, 'partial exists'),
        _chip(context, Icons.help_outline, grey, 'hash not checked'),
        if (trackedInCleanup == true)
          _chip(context, Icons.cleaning_services_rounded, Colors.green.shade600, 'in Pending Cleanup'),
        if (trackedInCleanup == false)
          _chip(context, Icons.cleaning_services_outlined, Colors.orange.shade700, 'not tracked — tick to add'),
        if (v.immichApplicable)
          switch (v.immich) {
            VerifyState.yes => _chip(context, Icons.photo_library_rounded, Colors.green.shade600, 'Immich ✓'),
            VerifyState.no => _chip(
              context,
              Icons.image_not_supported_outlined,
              context.colorScheme.error,
              'Immich missing',
            ),
            VerifyState.unknown => _chip(context, Icons.hourglass_empty, grey, 'Immich…'),
          },
      ],
    );
  }
}

// ---------------------------------------------------------------------------
// Step 4: Upload progress
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Step 4: Upload progress — Immich-style cards with speed + ETA
// ---------------------------------------------------------------------------

/// The decoded server folder from an upload folder URL (Q1), or null if absent.
String? _folderDisplay(String? folderUrl) {
  if (folderUrl == null) {
    return null;
  }
  try {
    final segs = Uri.parse(folderUrl).pathSegments.where((s) => s.isNotEmpty);
    return '/${segs.join('/')}';
  } catch (_) {
    return null;
  }
}

/// Q1: shows where the selected files will be uploaded, before starting.
/// One automatic folder on the banner: tap for a menu of ready-made names (other place names, no place),
/// with typing a name as the last choice.
class _FolderChoice extends StatelessWidget {
  final String proposed;
  final String current;
  final int groups;
  final List<String> choices;
  final void Function(String proposed, String chosen)? onPick;
  final void Function(String proposed)? onType;

  static const _typeIt = '\u0000type';

  const _FolderChoice({
    required this.proposed,
    required this.current,
    required this.groups,
    required this.choices,
    this.onPick,
    this.onType,
  });

  @override
  Widget build(BuildContext context) {
    final primary = context.colorScheme.primary;
    final options = [...choices, if (!choices.contains(current)) current];
    return PopupMenuButton<String>(
      tooltip: 'Choose a folder name',
      enabled: onPick != null || onType != null,
      onSelected: (v) => v == _typeIt ? onType?.call(proposed) : onPick?.call(proposed, v),
      itemBuilder: (_) => [
        for (final o in options) CheckedPopupMenuItem<String>(value: o, checked: o == current, child: Text(o)),
        const PopupMenuDivider(),
        const PopupMenuItem<String>(
          value: _typeIt,
          child: ListTile(
            dense: true,
            contentPadding: EdgeInsets.zero,
            leading: Icon(Icons.edit_outlined),
            title: Text('Type a name…'),
          ),
        ),
      ],
      child: Padding(
        padding: const EdgeInsets.symmetric(vertical: 3),
        child: Row(
          children: [
            Expanded(
              child: Text(
                '/$current  ($groups group${groups == 1 ? '' : 's'})',
                style: context.textTheme.bodySmall?.copyWith(color: primary),
              ),
            ),
            Icon(Icons.arrow_drop_down_rounded, size: 22, color: primary),
          ],
        ),
      ),
    );
  }
}

/// Files the scan left out because they are named like camera footage but are not photos or videos.
class _LeftOutNote extends StatelessWidget {
  final String text;
  const _LeftOutNote({required this.text});

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.only(bottom: 8),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Icon(Icons.info_outline_rounded, size: 18, color: context.colorScheme.onSurfaceVariant),
          const SizedBox(width: 8),
          Expanded(
            child: Text(
              text,
              style: context.textTheme.bodySmall?.copyWith(color: context.colorScheme.onSurfaceVariant),
            ),
          ),
        ],
      ),
    );
  }
}

/// "Delete originals after upload" for this import only: starts from the setting; changing it here does not
/// change the setting.
class _DeleteOriginalsSwitch extends ConsumerWidget {
  final bool? value;
  final ValueChanged<bool> onChanged;
  const _DeleteOriginalsSwitch({required this.value, required this.onChanged});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final setting = ref.watch(appConfigProvider.select((c) => c.copyparty.autoDeleteAfterVerify));
    final on = value ?? setting;
    final changed = on != setting;
    return Padding(
      padding: const EdgeInsets.only(bottom: 8),
      child: Row(
        children: [
          Icon(
            on ? Icons.delete_sweep_outlined : Icons.sd_card_outlined,
            size: 20,
            color: on ? context.colorScheme.error : context.colorScheme.primary,
          ),
          const SizedBox(width: 8),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text('Delete originals after upload', style: context.textTheme.bodyMedium),
                Text(
                  changed
                      ? 'This import only (your setting is ${setting ? 'on' : 'off'})'
                      : (on ? 'Each original is checked against the upload first' : 'Originals stay on the card'),
                  style: context.textTheme.labelSmall?.copyWith(
                    color: changed ? context.colorScheme.tertiary : context.colorScheme.onSurfaceVariant,
                  ),
                ),
              ],
            ),
          ),
          Switch(value: on, onChanged: onChanged),
        ],
      ),
    );
  }
}

class _DestinationBanner extends ConsumerWidget {
  final bool planning;
  final AutoFolderPlan? plan;
  final Map<String, String> renames;
  final void Function(String proposed)? onRename;
  final void Function(String proposed, String chosen)? onPick;

  const _DestinationBanner({this.planning = false, this.plan, this.renames = const {}, this.onRename, this.onPick});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final cp = ref.watch(appConfigProvider.select((c) => c.copyparty));
    final host = cp.hostUrl.replaceAll(RegExp(r'/+$'), '');
    final path = '/${cp.uploadPath.replaceAll(RegExp(r'^/+|/+$'), '')}';
    return Container(
      width: double.infinity,
      margin: const EdgeInsets.only(bottom: 12),
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 10),
      decoration: BoxDecoration(
        color: context.colorScheme.surfaceContainerHighest.withValues(alpha: 0.4),
        borderRadius: BorderRadius.circular(8),
      ),
      child: Row(
        children: [
          Icon(Icons.folder_outlined, size: 18, color: context.colorScheme.primary),
          const SizedBox(width: 8),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text('Uploading to', style: context.textTheme.labelSmall),
                Text('$host$path', style: context.textTheme.bodySmall?.copyWith(fontWeight: FontWeight.w600)),
                if (planning)
                  Text(
                    'Naming folders from the camera, date and place…',
                    style: context.textTheme.labelSmall?.copyWith(color: context.colorScheme.primary),
                  )
                else if (plan != null)
                  for (final e in plan!.folders.entries)
                    _FolderChoice(
                      proposed: e.key,
                      current: renames[e.key] ?? e.key,
                      groups: e.value,
                      choices: plan!.alternatives[e.key] ?? [e.key],
                      onPick: onPick,
                      onType: onRename,
                    )
                else if (cp.recreateFolderStructure)
                  Text(
                    '+ recreating folder structure',
                    style: context.textTheme.labelSmall?.copyWith(color: context.colorScheme.primary),
                  ),
              ],
            ),
          ),
        ],
      ),
    );
  }
}

class _UploadProgressStep extends ConsumerWidget {
  final ImportSessionState session;
  final VoidCallback onCancel;
  final VoidCallback onAddFolders;
  const _UploadProgressStep(this.session, {required this.onCancel, required this.onAddFolders});

  Future<void> _confirmCancel(BuildContext context) async {
    final stop = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Stop uploading?'),
        content: const Text(
          'This stops the current upload. Files already uploaded are kept on '
          'the server; the rest can be resumed later from where they left off.',
        ),
        actions: [
          TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('Keep uploading')),
          FilledButton(
            style: FilledButton.styleFrom(backgroundColor: ctx.colorScheme.error),
            onPressed: () => Navigator.pop(ctx, true),
            child: const Text('Stop'),
          ),
        ],
      ),
    );
    if (stop == true) {
      onCancel();
    }
  }

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    // Only show the files the user actually chose to upload this run — not the
    // whole card. (selectedPaths is null only for legacy "upload everything".)
    final selected = session.selectedPaths;
    bool keep(UploadFile f) => selected == null || selected.contains(f.localPath);

    // Show groups in the ORDER they upload, so the first group is at the top
    // (not scan order, which looks random once "upload smallest first" reorders
    // the actual queue). Smallest-first → sort by group size; otherwise keep
    // scan order (= upload order for the unsorted case).
    final sortSmallest = ref.watch(appConfigProvider.select((c) => c.copyparty.sortSmallestFirst));
    final visibleSets = session.uploadSets.where((s) => s.files.any(keep)).toList();
    if (sortSmallest) {
      visibleSets.sort((a, b) => a.totalBytes.compareTo(b.totalBytes));
    }
    // Pin groups with ACTIVE work (uploading/copying/hashing) to the top, then
    // still-pending groups, done/failed groups last — so the current upload is
    // always visible even after more folders are appended. Decorate-sort keeps
    // the order stable within each band (List.sort is not stable). (item 10)
    int setRank(UploadSet s) {
      var rank = 2;
      for (final f in s.files.where(keep)) {
        final active =
            f.staging ||
            (f.status != UploadFileStatus.pending &&
                f.status != UploadFileStatus.receiptWritten &&
                f.status != UploadFileStatus.failed &&
                f.status != UploadFileStatus.skipped &&
                !(f.status == UploadFileStatus.confirmed && !f.needsImmich));
        if (active) {
          return 0;
        }
        if (f.status == UploadFileStatus.pending) {
          rank = 1;
        }
      }
      return rank;
    }

    final decorated = [for (var i = 0; i < visibleSets.length; i++) (i: i, set: visibleSets[i])];
    decorated.sort((a, b) {
      final r = setRank(a.set).compareTo(setRank(b.set));
      return r != 0 ? r : a.i.compareTo(b.i);
    });
    final orderedSets = decorated.map((d) => d.set).toList();
    final allFiles = session.uploadSets.expand((s) => s.files).where(keep).toList();
    final totalBytes = allFiles.fold<int>(0, (s, f) => s + f.sizeBytes);
    // Bytes actually UPLOADED to a backend. `uploadedBytes` doubles as the
    // per-file bar value for the hashing and copy-to-phone phases too, so it must
    // NOT be summed blindly — a file that's been copied to the phone (or hashed)
    // but not yet uploaded would wrongly inflate this. Count a finished file's
    // full size, an in-flight upload's live bytes, and everything else as 0. (feedback)
    final doneBytes = allFiles.fold<int>(0, (s, f) {
      final fileDone =
          f.status == UploadFileStatus.receiptWritten || (f.status == UploadFileStatus.confirmed && !f.needsImmich);
      if (fileDone) {
        return s + f.sizeBytes;
      }
      if (f.status == UploadFileStatus.uploading || f.status == UploadFileStatus.immichUploading) {
        return s + f.uploadedBytes;
      }
      return s;
    });
    final activeCount = allFiles
        .where(
          (f) =>
              f.status != UploadFileStatus.receiptWritten &&
              f.status != UploadFileStatus.failed &&
              !(f.status == UploadFileStatus.confirmed && !f.needsImmich),
        )
        .length;

    // item 1: the xx/yy top line counts upload OPERATIONS, not files — a file
    // going to BOTH copyparty and Immich counts twice in the denominator, and
    // xx ticks up as each backend confirms (never during hashing, since neither
    // copypartyConfirmed nor immichConfirmed flips while hashing).
    int opsTotal = 0;
    int opsDone = 0;
    for (final f in allFiles) {
      if (f.needsCopyparty) {
        opsTotal++;
        if (f.copypartyConfirmed) {
          opsDone++;
        }
      }
      if (f.needsImmich) {
        opsTotal++;
        if (f.immichConfirmed) {
          opsDone++;
        }
      }
    }

    // Cache-fill indicator: only meaningful when staging-to-phone is enabled,
    // and only during the actual upload run (session.cacheUsedBytes is 0 once
    // idle/complete). Shows the cache rising as files are copied ahead of the
    // upload and dropping again as each finished file's staged copy is discarded.
    final stagingEnabled = ref.watch(appConfigProvider.select((c) => c.copyparty.stageToLocalBeforeUpload));
    final cacheBudgetBytes = ref.watch(appConfigProvider.select((c) => c.copyparty.cacheSizeMb)) * 1024 * 1024;
    final cacheFraction = cacheBudgetBytes > 0 ? (session.cacheUsedBytes / cacheBudgetBytes).clamp(0.0, 1.0) : 0.0;
    // Files that couldn't be cached (e.g. the phone ran out of storage, not
    // just hit the configured cache budget) and quietly fell back to reading
    // straight from the card — without this, a user who sees "mostly staged"
    // has no way to know one of these still needs the card connected.
    // Only files still waiting on the card count: once a file is uploaded, skipped, failed or cached after
    // all, it no longer needs the card. Grouped by cause, so "phone storage full" is said only when it is.
    final fallbackByCause = <CacheFailure, int>{};
    for (final f in allFiles) {
      if (!f.stagingFallback ||
          f.stagedReady ||
          f.status == UploadFileStatus.receiptWritten ||
          f.status == UploadFileStatus.failed ||
          f.status == UploadFileStatus.skipped ||
          (f.status == UploadFileStatus.confirmed && !f.needsImmich)) {
        continue;
      }
      final cause = cacheFailureOf(f.stagingFallbackReason ?? '');
      fallbackByCause[cause] = (fallbackByCause[cause] ?? 0) + 1;
    }
    final fallbackWarnings = cacheFailureWarnings(fallbackByCause);

    return Column(
      children: [
        LinearProgressIndicator(value: opsTotal > 0 ? opsDone / opsTotal : null, minHeight: 4),
        Padding(
          padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 10),
          child: Row(
            children: [
              _SectionBadge(label: 'Uploading', count: activeCount, color: context.colorScheme.primary),
              const Spacer(),
              Text(
                '$opsDone / $opsTotal uploads  '
                '${formatHumanReadableBytes(doneBytes, 1)} / '
                '${formatHumanReadableBytes(totalBytes, 1)}',
                style: context.textTheme.bodySmall?.copyWith(
                  color: context.colorScheme.onSurface.withValues(alpha: 0.6),
                ),
              ),
            ],
          ),
        ),
        if (stagingEnabled)
          Padding(
            padding: const EdgeInsets.fromLTRB(16, 0, 16, 10),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(
                  children: [
                    Icon(
                      Icons.sd_storage_outlined,
                      size: 14,
                      color: context.colorScheme.onSurface.withValues(alpha: 0.6),
                    ),
                    const SizedBox(width: 4),
                    Text(
                      'Phone cache: ${formatHumanReadableBytes(session.cacheUsedBytes, 1)} / '
                      '${formatHumanReadableBytes(cacheBudgetBytes, 1)} '
                      '(${(cacheFraction * 100).round()}%)',
                      style: context.textTheme.bodySmall?.copyWith(
                        color: context.colorScheme.onSurface.withValues(alpha: 0.6),
                      ),
                    ),
                  ],
                ),
                const SizedBox(height: 4),
                ClipRRect(
                  borderRadius: BorderRadius.circular(2),
                  child: LinearProgressIndicator(
                    value: cacheFraction,
                    minHeight: 3,
                    backgroundColor: context.colorScheme.surfaceContainerHighest,
                  ),
                ),
              ],
            ),
          ),
        for (final warning in fallbackWarnings)
          Container(
            width: double.infinity,
            margin: const EdgeInsets.fromLTRB(16, 0, 16, 10),
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
            decoration: BoxDecoration(
              color: context.colorScheme.errorContainer.withValues(alpha: 0.5),
              borderRadius: BorderRadius.circular(8),
            ),
            child: Row(
              children: [
                Icon(Icons.warning_amber_rounded, size: 16, color: context.colorScheme.error),
                const SizedBox(width: 8),
                Expanded(
                  child: Text(warning, style: context.textTheme.bodySmall?.copyWith(color: context.colorScheme.error)),
                ),
              ],
            ),
          ),
        const Divider(height: 1),
        Expanded(
          child: ListView.builder(
            padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
            itemCount: orderedSets.length,
            itemBuilder: (ctx, i) => _ProgressSetSection(
              set: orderedSets[i],
              selectedPaths: selected,
              rootPath: orderedSets[i].rootPath ?? session.directoryPath,
              onSkipFile: (f) => ref.read(importSessionProvider.notifier).skipCurrentFile(f.localPath),
              onRetryFile: (f) => ref.read(importSessionProvider.notifier).retryFile(f.localPath),
              onKeepOriginal: (f) => ref.read(importSessionProvider.notifier).keepOriginal(f.localPath),
            ),
          ),
        ),
        SafeArea(
          top: false,
          child: Padding(
            padding: const EdgeInsets.fromLTRB(16, 4, 16, 12),
            child: _ProgressActions(
              session: session,
              onAddFolders: onAddFolders,
              onStop: () => _confirmCancel(context),
            ),
          ),
        ),
      ],
    );
  }
}

/// The buttons under the progress list. Pause pauses everything at once. When paused (with the phone cache on)
/// Resume is split in three: everything, only the card copy into the cache, or only the uploads of cached files.
class _ProgressActions extends ConsumerWidget {
  final ImportSessionState session;
  final VoidCallback onAddFolders;
  final VoidCallback onStop;
  const _ProgressActions({required this.session, required this.onAddFolders, required this.onStop});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final notifier = ref.read(importSessionProvider.notifier);
    final caching = ref.watch(appConfigProvider.select((c) => c.copyparty.stageToLocalBeforeUpload));
    const tall = Size.fromHeight(48);
    final addFolders = OutlinedButton.icon(
      onPressed: onAddFolders,
      icon: const Icon(Icons.create_new_folder_outlined),
      label: const Text('Add folders'),
      style: OutlinedButton.styleFrom(minimumSize: tall),
    );
    final stop = OutlinedButton.icon(
      onPressed: onStop,
      icon: const Icon(Icons.stop_circle_outlined),
      label: const Text('Stop'),
      style: OutlinedButton.styleFrom(
        minimumSize: tall,
        foregroundColor: context.colorScheme.error,
        side: BorderSide(color: context.colorScheme.error.withValues(alpha: 0.5)),
      ),
    );
    final Widget middle = session.paused
        ? FilledButton.icon(
            onPressed: () => unawaited(notifier.resumeUpload()),
            icon: const Icon(Icons.play_arrow_rounded),
            label: Text(caching ? 'Resume all' : 'Resume'),
            style: FilledButton.styleFrom(minimumSize: tall),
          )
        : OutlinedButton.icon(
            onPressed: notifier.pauseUpload,
            icon: const Icon(Icons.pause_rounded),
            label: const Text('Pause'),
            style: OutlinedButton.styleFrom(minimumSize: tall),
          );
    final row = Row(
      children: [
        Expanded(child: addFolders),
        const SizedBox(width: 12),
        Expanded(child: middle),
        const SizedBox(width: 12),
        Expanded(child: stop),
      ],
    );
    if (!session.paused || !caching) {
      return row;
    }
    return Column(
      mainAxisSize: MainAxisSize.min,
      children: [
        Row(
          children: [
            Expanded(
              child: FilledButton.tonalIcon(
                onPressed: () => unawaited(notifier.resumeUpload(mode: ResumeMode.cacheOnly)),
                icon: const Icon(Icons.sd_card_outlined),
                label: const Text('Cache only'),
                style: FilledButton.styleFrom(minimumSize: tall),
              ),
            ),
            const SizedBox(width: 12),
            Expanded(
              child: FilledButton.tonalIcon(
                onPressed: () => unawaited(notifier.resumeUpload(mode: ResumeMode.uploadOnly)),
                icon: const Icon(Icons.cloud_upload_outlined),
                label: const Text('Upload only'),
                style: FilledButton.styleFrom(minimumSize: tall),
              ),
            ),
          ],
        ),
        const SizedBox(height: 8),
        row,
      ],
    );
  }
}

class _SectionBadge extends StatelessWidget {
  final String label;
  final int count;
  final Color color;
  const _SectionBadge({required this.label, required this.count, required this.color});

  @override
  Widget build(BuildContext context) {
    return Row(
      mainAxisSize: MainAxisSize.min,
      children: [
        Text(
          label,
          style: context.textTheme.titleSmall?.copyWith(fontWeight: FontWeight.w600, color: color),
        ),
        const SizedBox(width: 6),
        Container(
          padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
          decoration: BoxDecoration(color: color.withValues(alpha: 0.15), borderRadius: BorderRadius.circular(12)),
          child: Text(
            '$count',
            style: context.textTheme.labelSmall?.copyWith(fontWeight: FontWeight.bold, color: color),
          ),
        ),
      ],
    );
  }
}

class _ProgressSetSection extends StatelessWidget {
  final UploadSet set;
  final Set<String>? selectedPaths;
  final String? rootPath;
  final void Function(UploadFile)? onSkipFile;
  final void Function(UploadFile)? onRetryFile;
  final void Function(UploadFile)? onKeepOriginal;
  const _ProgressSetSection({
    required this.set,
    this.selectedPaths,
    this.rootPath,
    this.onSkipFile,
    this.onRetryFile,
    this.onKeepOriginal,
  });

  @override
  Widget build(BuildContext context) {
    final files = selectedPaths == null
        ? set.files
        : set.files.where((f) => selectedPaths!.contains(f.localPath)).toList();
    final setBytes = files.fold<int>(0, (s, f) => s + f.sizeBytes);
    // Show the subfolder the group came from, like the picker does. (item 14)
    final relPath = _relPathUtil(rootPath, set.directoryPath);
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Padding(
          padding: const EdgeInsets.only(top: 10, bottom: 4),
          child: Row(
            children: [
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      set.displayName,
                      style: context.textTheme.labelMedium?.copyWith(fontWeight: FontWeight.w600),
                      overflow: TextOverflow.ellipsis,
                    ),
                    if (relPath.isNotEmpty)
                      Text(
                        relPath,
                        style: context.textTheme.labelSmall?.copyWith(
                          color: context.colorScheme.onSurface.withValues(alpha: 0.5),
                          fontFamily: 'monospace',
                        ),
                        overflow: TextOverflow.ellipsis,
                      ),
                    _DestFolderLine(set: set),
                  ],
                ),
              ),
              Text(
                formatHumanReadableBytes(setBytes, 1),
                style: context.textTheme.labelSmall?.copyWith(
                  color: context.colorScheme.onSurface.withValues(alpha: 0.5),
                ),
              ),
            ],
          ),
        ),
        ...files.map(
          (f) => Padding(
            padding: const EdgeInsets.only(bottom: 8),
            child: CopypartyProgressFileCard(
              file: f,
              onSkip: onSkipFile == null ? null : () => onSkipFile!(f),
              onRetry: onRetryFile == null ? null : () => onRetryFile!(f),
              onKeepOriginal: onKeepOriginal == null ? null : () => onKeepOriginal!(f),
            ),
          ),
        ),
        const SizedBox(height: 4),
      ],
    );
  }
}

/// "45s" under a minute, "m:ss" from a minute up.
String _formatTransferDuration(Duration d) {
  final total = d.inSeconds;
  if (total < 60) {
    return '${total}s';
  }
  return '${total ~/ 60}:${(total % 60).toString().padLeft(2, '0')}';
}

String _formatTransferSpeed(double bytesPerSec) {
  final mib = bytesPerSec / (1024 * 1024);
  return mib >= 1 ? '${mib.toStringAsFixed(1)} MiB/s' : '${(mib * 1024).round()} KiB/s';
}

/// "· 45s · avg 12.3 MiB/s" for a finished transfer, or null when the file never
/// transferred (already on server) or timing wasn't captured. Read from the
/// model so it's identical on the progress and completion screens. (item 2)
String? _doneTimingSuffix(UploadFile f) {
  final el = f.transferElapsed;
  if (f.alreadyOnServer || el == null) {
    return null;
  }
  final secs = el.inMilliseconds / 1000.0;
  final avg = _formatTransferSpeed(secs > 0 ? f.sizeBytes / secs : 0);
  return '${_formatTransferDuration(el)} · avg $avg';
}

/// Same idea as [_doneTimingSuffix] but for the copy-to-phone (staging) phase
/// — null when staging timing wasn't captured (e.g. an already-valid cached
/// copy was reused instead of a fresh copy).
String? _stageTimingSuffix(UploadFile f) {
  final el = f.stageElapsed;
  if (el == null) {
    return null;
  }
  final secs = el.inMilliseconds / 1000.0;
  final avg = _formatTransferSpeed(secs > 0 ? f.sizeBytes / secs : 0);
  return '${_formatTransferDuration(el)} · avg $avg';
}

class CopypartyProgressFileCard extends StatefulWidget {
  final UploadFile file;
  // batch3 item 6: invoked to skip this file while it's the one being worked on.
  final VoidCallback? onSkip;
  // Invoked from the skipped-file card's retry icon to requeue it.
  final VoidCallback? onRetry;
  // Skips the background check of the original before its delete; the original is kept.
  final VoidCallback? onKeepOriginal;
  const CopypartyProgressFileCard({super.key, required this.file, this.onSkip, this.onRetry, this.onKeepOriginal});

  @override
  State<CopypartyProgressFileCard> createState() => _ProgressFileCardState();
}

class _ProgressFileCardState extends State<CopypartyProgressFileCard> {
  final _speedCalc = UploadSpeedCalculator();
  String _speed = '-- MiB/s';
  String _eta = '--:--';
  String? _prevPhase;

  // Every phase whose uploadedBytes ticks: copying-to-phone, hashing, chunk
  // upload, Immich upload. The meter resets at each phase boundary because the
  // byte counter restarts. (batch3 item 7 — speed/eta for copy+hash too)
  String? _phaseKey(UploadFile f) {
    if (f.staging) {
      return 'copy';
    }
    return switch (f.status) {
      UploadFileStatus.hashing => 'hash',
      UploadFileStatus.uploading => 'up',
      UploadFileStatus.immichUploading => 'immich',
      UploadFileStatus.verifyingSource => 'verify',
      _ => null,
    };
  }

  @override
  void didUpdateWidget(CopypartyProgressFileCard old) {
    super.didUpdateWidget(old);
    final f = widget.file;
    final phase = _phaseKey(f);

    if (phase != null && phase != _prevPhase) {
      _speedCalc.reset();
    }
    if (phase != null) {
      _speedCalc.update(f.uploadedBytes, f.sizeBytes);
      _speed = _speedCalc.speedAsString;
      _eta = _speedCalc.timeRemainingAsString;
    }
    _prevPhase = phase;
  }

  /// "22.3 / 27.9 MiB" (unit shown once when both share it), else "980 KiB / 27.9 MiB".
  static String _pairBytes(int done, int total) {
    final totalStr = formatHumanReadableBytes(total, 1);
    // 3 decimals on the LIVE value once it reaches GiB — at slow speeds a
    // 1-decimal GiB value doesn't visibly move between refreshes. (item 8)
    final doneStr = formatHumanReadableBytes(done, done >= 1024 * 1024 * 1024 ? 3 : 1);
    final totalUnit = totalStr.split(' ').last;
    final doneParts = doneStr.split(' ');
    if (doneParts.length == 2 && doneParts.last == totalUnit) {
      return '${doneParts.first} / $totalStr';
    }
    return '$doneStr / $totalStr';
  }

  /// A small pill showing which backend the bytes are currently going to
  /// (Copyparty vs Immich), so a "both" file makes its two phases obvious.
  Widget _phaseChip(BuildContext context, UploadFile file) {
    // Copying to local phone storage (batch item 4). A prefetched file copies
    // ahead while still `pending`, so key this off the transient flag, not status.
    if (file.staging) {
      // A resumed partial re-hashes what's already on disk before any new
      // bytes are copied — same byte counter climbing from 0 as a real copy,
      // so label it honestly or it reads as the copy restarting from scratch.
      return file.verifyingResume
          ? _chip(context, 'Verifying', Icons.fact_check_outlined, context.colorScheme.tertiary)
          : _chip(context, 'Caching', Icons.phone_android_rounded, context.colorScheme.secondary);
    }
    // Copy-ahead finished (copied AND hashed) — waiting for its upload turn.
    if (file.stagedReady) {
      return _chip(context, 'Cached', Icons.phonelink_ring_rounded, context.colorScheme.tertiary);
    }
    final (String label, IconData icon, Color color) = switch (file.status) {
      UploadFileStatus.hashing => ('Hashing', Icons.tag_rounded, context.colorScheme.onSurfaceVariant),
      UploadFileStatus.handshaking ||
      UploadFileStatus.uploading ||
      UploadFileStatus.confirmed => ('Copyparty', Icons.sd_card_rounded, context.colorScheme.primary),
      UploadFileStatus.immichUploading => ('Immich', Icons.cloud_upload_rounded, context.colorScheme.tertiary),
      UploadFileStatus.verifyingSource => (
        'Checking original before delete',
        Icons.fact_check_rounded,
        context.colorScheme.tertiary,
      ),
      _ => ('', Icons.circle, context.colorScheme.primary),
    };
    if (label.isEmpty) {
      return const SizedBox.shrink();
    }
    return _chip(context, label, icon, color);
  }

  Widget _chip(BuildContext context, String label, IconData icon, Color color) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
      decoration: BoxDecoration(
        color: color.withValues(alpha: 0.15),
        borderRadius: const BorderRadius.all(Radius.circular(10)),
      ),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          Icon(icon, size: 12, color: color),
          const SizedBox(width: 4),
          Text(
            label,
            style: context.textTheme.labelSmall?.copyWith(color: color, fontWeight: FontWeight.w600),
          ),
        ],
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final file = widget.file;
    final isDone =
        file.status == UploadFileStatus.receiptWritten ||
        (file.status == UploadFileStatus.confirmed && !file.needsImmich);
    final isFailed = file.status == UploadFileStatus.failed;
    // User-skipped (batch3 item 6) is terminal on this card too.
    final isSkipped = file.status == UploadFileStatus.skipped;
    final isActive = !isDone && !isFailed && !isSkipped;
    // Copying to phone (staging, batch item 4) can happen while status is still
    // `pending` (a prefetched file copies ahead but must stay pickable by the
    // loop), so it's driven by the transient flag, not the status.
    final isCopying = file.staging;
    // Copy-ahead finished (copied + hashed), waiting for its upload turn.
    final isCopied = file.stagedReady && !isCopying;
    // Hashing is a LOCAL checksum pass, not a network transfer — don't show
    // "transferred / MiB/s" for it (item 1).
    final isHashing = !isCopying && !isCopied && file.status == UploadFileStatus.hashing;

    final cardColor = isFailed
        ? context.colorScheme.errorContainer
        : isDone
        ? context.colorScheme.surfaceContainerLow
        : context.colorScheme.primaryContainer.withValues(alpha: 0.5);
    final borderColor = isFailed
        ? context.colorScheme.error.withValues(alpha: 0.3)
        : isDone
        ? context.colorScheme.outline.withValues(alpha: 0.15)
        : context.colorScheme.primary.withValues(alpha: 0.3);

    return Card(
      elevation: 0,
      color: cardColor,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(12),
        side: BorderSide(color: borderColor),
      ),
      child: Padding(
        padding: const EdgeInsets.all(12),
        child: Row(
          crossAxisAlignment: CrossAxisAlignment.center,
          children: [
            _FileTypeIcon(filename: file.filename, isDone: isDone, isFailed: isFailed),
            const SizedBox(width: 12),
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                mainAxisSize: MainAxisSize.min,
                children: [
                  Row(
                    children: [
                      Expanded(
                        child: Text(
                          file.filename,
                          style: context.textTheme.bodyMedium?.copyWith(fontWeight: FontWeight.w600),
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                        ),
                      ),
                      if (isActive) ...[const SizedBox(width: 8), _phaseChip(context, file)],
                      // Copying-to-phone deliberately keeps status `pending`
                      // (so the upload loop can still pick the file up — see
                      // isCopying above), which meant the mid-work condition
                      // below (status != pending) hid the skip button for the
                      // entire copy phase. isCopying is the actual "is real
                      // work happening on this file right now" signal for
                      // that phase. (fixes: skip missing while copying)
                      if (widget.onSkip != null &&
                          isActive &&
                          (file.status != UploadFileStatus.pending || isCopying)) ...[
                        const SizedBox(width: 4),
                        // batch3 item 6: skip THIS file and move on to the next.
                        InkWell(
                          onTap: widget.onSkip,
                          borderRadius: BorderRadius.circular(10),
                          child: Padding(
                            padding: const EdgeInsets.symmetric(horizontal: 4, vertical: 2),
                            child: Icon(Icons.skip_next_rounded, size: 18, color: context.colorScheme.onSurfaceVariant),
                          ),
                        ),
                      ],
                    ],
                  ),
                  const SizedBox(height: 2),
                  Text(
                    isFailed
                        ? file.errorMessage ?? 'Upload failed'
                        : isSkipped
                        ? '${formatHumanReadableBytes(file.sizeBytes, 1)} · skipped'
                        : isDone
                        ? (file.alreadyOnServer
                              ? '${formatHumanReadableBytes(file.sizeBytes, 1)} · already on server (hash verified)'
                              : _doneTimingSuffix(file) != null
                              // total · elapsed · avg speed — read from the model (item 2)
                              ? '${formatHumanReadableBytes(file.sizeBytes, 1)} · ${_doneTimingSuffix(file)}'
                              : '${formatHumanReadableBytes(file.sizeBytes, 1)} · Done')
                        : isCopying
                        // Copying to phone (staging, batch item 4) % on the full
                        // bar so a large file being staged isn't a frozen 0%.
                        // Copying/hashing now show bytes + speed like uploads,
                        // with the est time in the right column. (items 7+8)
                        // A resumed partial re-verifies what's already on disk
                        // before any new copying — label it "verifying", not
                        // "copying", or it reads as restarting from scratch.
                        ? '${_pairBytes(file.uploadedBytes, file.sizeBytes)} · '
                              '${file.verifyingResume ? 'verifying' : 'cached'} '
                              '${(file.progress * 100).clamp(0, 100).toStringAsFixed(0)}% · $_speed'
                        : isCopied
                        // Fully staged, waiting for its upload turn. Include the
                        // copy's own elapsed/avg speed when captured — was
                        // silently dropped before, unlike the analogous "Done"
                        // (upload) timing line.
                        ? (_stageTimingSuffix(file) != null
                              ? '${formatHumanReadableBytes(file.sizeBytes, 1)} · cached in '
                                    '${_stageTimingSuffix(file)} · waiting to upload'
                              : '${formatHumanReadableBytes(file.sizeBytes, 1)} · copied to phone · waiting to upload')
                        : isHashing
                        ? '${_pairBytes(file.uploadedBytes, file.sizeBytes)} · hashing '
                              '${(file.progress * 100).clamp(0, 100).toStringAsFixed(0)}% · $_speed'
                        : file.status == UploadFileStatus.verifyingSource
                        ? '${_pairBytes(file.uploadedBytes, file.sizeBytes)} · on copyparty ✓ · re-reading the '
                              'original before deleting it ${(file.progress * 100).clamp(0, 100).toStringAsFixed(0)}%'
                        // transferred / total · speed
                        : '${_pairBytes(file.uploadedBytes, file.sizeBytes)} · $_speed',
                    style: context.textTheme.labelLarge?.copyWith(
                      color: isFailed
                          ? context.colorScheme.error
                          : context.colorScheme.onSurface.withValues(alpha: 0.6),
                    ),
                    maxLines: 2,
                    overflow: TextOverflow.ellipsis,
                  ),
                  // The check of the original running in the background (the queue moved on), with a way to skip it.
                  if (file.sourceCheckPending) ...[
                    const SizedBox(height: 4),
                    Row(
                      children: [
                        Icon(Icons.fact_check_outlined, size: 14, color: context.colorScheme.tertiary),
                        const SizedBox(width: 4),
                        Expanded(
                          child: Text(
                            file.sourceCheckBytes > 0
                                ? 'Checking the original before deleting it: '
                                      '${(file.sourceCheckBytes * 100 / max(1, file.sizeBytes)).clamp(0, 100).toStringAsFixed(0)}%'
                                : 'Waiting to check the original before deleting it',
                            style: context.textTheme.bodySmall?.copyWith(color: context.colorScheme.tertiary),
                          ),
                        ),
                        if (widget.onKeepOriginal != null)
                          Tooltip(
                            message: 'Skip the check and keep the original (delete it later in Free up space)',
                            child: InkWell(
                              onTap: widget.onKeepOriginal,
                              borderRadius: BorderRadius.circular(10),
                              child: Padding(
                                padding: const EdgeInsets.symmetric(horizontal: 4, vertical: 2),
                                child: Icon(
                                  Icons.skip_next_rounded,
                                  size: 18,
                                  color: context.colorScheme.onSurfaceVariant,
                                ),
                              ),
                            ),
                          ),
                      ],
                    ),
                  ],
                  // Whether the original was deleted, in full (never cut off).
                  if (file.sourceNote != null && !file.sourceCheckPending) ...[
                    const SizedBox(height: 4),
                    Text(
                      file.sourceNote!,
                      style: context.textTheme.bodySmall?.copyWith(
                        color: file.sourceNote!.startsWith('Original kept')
                            ? context.colorScheme.tertiary
                            : context.colorScheme.onSurface.withValues(alpha: 0.7),
                      ),
                    ),
                  ],
                  if (isActive && file.sizeBytes > 0) ...[
                    const SizedBox(height: 8),
                    ClipRRect(
                      borderRadius: BorderRadius.circular(4),
                      child: LinearProgressIndicator(
                        value: file.progress,
                        backgroundColor: context.colorScheme.primary.withValues(alpha: 0.2),
                        valueColor: AlwaysStoppedAnimation(context.colorScheme.primary),
                        minHeight: 4,
                      ),
                    ),
                  ],
                ],
              ),
            ),
            const SizedBox(width: 12),
            SizedBox(
              width: 56,
              child: isFailed
                  // Failed files get a Retry too (reuses the staged copy, so a large file is not
                  // copied off the card again).
                  ? (widget.onRetry == null
                        ? Icon(Icons.error_rounded, color: context.colorScheme.error, size: 28)
                        : Tooltip(
                            message: 'Retry this file',
                            child: InkWell(
                              onTap: widget.onRetry,
                              borderRadius: BorderRadius.circular(20),
                              child: Padding(
                                padding: const EdgeInsets.all(4),
                                child: Icon(Icons.replay_rounded, color: context.colorScheme.error, size: 26),
                              ),
                            ),
                          ))
                  : isSkipped
                  // Tappable when a retry handler is wired up: requeue this
                  // ONE file instead of only being able to retry via a bulk
                  // "failed files" action or waiting for the whole session.
                  ? (widget.onRetry == null
                        ? Icon(Icons.skip_next_rounded, color: context.colorScheme.onSurfaceVariant, size: 26)
                        : Tooltip(
                            message: 'Retry this file',
                            child: InkWell(
                              onTap: widget.onRetry,
                              borderRadius: BorderRadius.circular(20),
                              child: Padding(
                                padding: const EdgeInsets.all(4),
                                child: Icon(Icons.replay_rounded, color: context.colorScheme.primary, size: 26),
                              ),
                            ),
                          ))
                  : isDone
                  ? const Icon(Icons.check_circle_rounded, color: Colors.green, size: 28)
                  : isCopied
                  // Copied to phone, waiting its turn — a ready check, not "100%".
                  ? Icon(Icons.phonelink_ring_rounded, color: context.colorScheme.tertiary, size: 26)
                  : Column(
                      mainAxisSize: MainAxisSize.min,
                      crossAxisAlignment: CrossAxisAlignment.end,
                      children: [
                        Text(
                          '${(file.progress * 100).clamp(0, 100).toStringAsFixed(0)}%',
                          textAlign: TextAlign.right,
                          style: context.textTheme.titleMedium?.copyWith(
                            fontWeight: FontWeight.bold,
                            color: context.colorScheme.primary,
                          ),
                        ),
                        if (_eta != '--:--')
                          Text(
                            'est $_eta',
                            textAlign: TextAlign.right,
                            style: context.textTheme.labelSmall?.copyWith(
                              color: context.colorScheme.onSurface.withValues(alpha: 0.5),
                            ),
                          ),
                      ],
                    ),
            ),
          ],
        ),
      ),
    );
  }
}

class _FileTypeIcon extends StatelessWidget {
  final String filename;
  final bool isDone;
  final bool isFailed;

  const _FileTypeIcon({required this.filename, required this.isDone, required this.isFailed});

  static IconData _iconFor(String name) {
    final ext = name.toLowerCase().split('.').last;
    return switch (ext) {
      'jpg' || 'jpeg' || 'png' || 'heic' || 'heif' || 'webp' => Icons.image_rounded,
      'mp4' || 'mov' || 'lrv' || 'avi' || 'mkv' => Icons.videocam_rounded,
      _ => Icons.insert_drive_file_rounded,
    };
  }

  @override
  Widget build(BuildContext context) {
    final color = isFailed
        ? context.colorScheme.error
        : isDone
        ? Colors.green
        : context.colorScheme.primary;
    return Container(
      width: 48,
      height: 48,
      decoration: BoxDecoration(color: color.withValues(alpha: 0.15), borderRadius: BorderRadius.circular(8)),
      child: Icon(_iconFor(filename), size: 24, color: color),
    );
  }
}

// ---------------------------------------------------------------------------
// Step 5: Completion
// ---------------------------------------------------------------------------

class _CompletionStep extends ConsumerStatefulWidget {
  final ImportSessionState session;
  const _CompletionStep(this.session);

  @override
  ConsumerState<_CompletionStep> createState() => _CompletionStepState();
}

class _CompletionStepState extends ConsumerState<_CompletionStep> {
  late Set<String> _checkedForDeletion;

  @override
  void initState() {
    super.initState();
    _checkedForDeletion = widget.session.uploadSets
        .expand((s) => s.files)
        .where((f) => f.safeToDelete)
        .map((f) => f.localPath)
        .toSet();
  }

  @override
  Widget build(BuildContext context) {
    final session = ref.watch(importSessionProvider);
    final allFiles = session.uploadSets.expand((s) => s.files).toList();

    // Only files that were actually part of THIS upload count toward the
    // success/error tally. Files left as `pending` were skipped (unselected)
    // and user-skipped files (batch3 item 6) are a deliberate choice — neither
    // must turn a clean run into "Completed with errors". (Issue 1)
    final attempted = allFiles
        .where((f) => f.status != UploadFileStatus.pending && f.status != UploadFileStatus.skipped)
        .toList();
    final userSkipped = allFiles.where((f) => f.status == UploadFileStatus.skipped).length;
    final cpSucceeded = attempted.where((f) => f.copypartyConfirmed).length;
    final cpNeeded = attempted.where((f) => f.needsCopyparty).length;
    final imSucceeded = attempted.where((f) => f.immichConfirmed).length;
    final imNeeded = attempted.where((f) => f.needsImmich).length;
    final failed = attempted.where((f) => f.status == UploadFileStatus.failed).length;
    final hasErrors = failed > 0 || cpSucceeded < cpNeeded;

    // items 2/3: distinguish a STOPPED run from a finished one, and count the
    // selected files that never got uploaded (still pending) so they can resume.
    final stopped = session.cancelled;
    final selected = session.selectedPaths;
    bool sel(UploadFile f) => selected == null || selected.contains(f.localPath);
    final remaining = allFiles.where((f) => sel(f) && f.status == UploadFileStatus.pending).length;

    final checkedFiles = allFiles.where((f) => _checkedForDeletion.contains(f.localPath)).toList();

    final headerColor = stopped
        ? context.colorScheme.tertiaryContainer
        : (hasErrors ? context.colorScheme.errorContainer : context.colorScheme.primaryContainer);
    final onHeaderColor = stopped
        ? context.colorScheme.onTertiaryContainer
        : (hasErrors ? context.colorScheme.onErrorContainer : context.colorScheme.onPrimaryContainer);
    final headerText = stopped ? 'Upload stopped' : (hasErrors ? 'Completed with errors' : 'Upload Complete');
    final headerIcon = stopped
        ? Icons.stop_circle_rounded
        : (hasErrors ? Icons.warning_rounded : Icons.check_circle_rounded);

    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        // Header banner
        Container(
          color: headerColor,
          padding: const EdgeInsets.fromLTRB(16, 14, 16, 12),
          child: Row(
            children: [
              Icon(headerIcon, color: onHeaderColor, size: 26),
              const SizedBox(width: 10),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(headerText, style: context.textTheme.titleLarge?.copyWith(color: onHeaderColor)),
                    if (stopped)
                      Text(
                        '$cpSucceeded uploaded · $remaining not uploaded',
                        style: context.textTheme.bodySmall?.copyWith(color: onHeaderColor),
                      ),
                  ],
                ),
              ),
            ],
          ),
        ),
        // Stats chips
        Padding(
          padding: const EdgeInsets.fromLTRB(16, 10, 16, 6),
          child: Wrap(
            spacing: 12,
            children: [
              _StatChip(
                icon: Icons.cloud_done_rounded,
                label: 'CP $cpSucceeded/$cpNeeded',
                ok: cpSucceeded == cpNeeded,
              ),
              if (imNeeded > 0)
                _StatChip(
                  icon: Icons.photo_library_rounded,
                  label: 'Immich $imSucceeded/$imNeeded',
                  ok: imSucceeded == imNeeded,
                ),
              if (failed > 0) _StatChip(icon: Icons.error_outline_rounded, label: '$failed failed', ok: false),
              if (userSkipped > 0) _StatChip(icon: Icons.skip_next_rounded, label: '$userSkipped skipped', ok: true),
              if (remaining > 0)
                _StatChip(icon: Icons.pause_circle_outline_rounded, label: '$remaining remaining', ok: false),
            ],
          ),
        ),
        const Divider(height: 1),
        // Per-group file list — only the files the user actually selected for
        // THIS run, not every scanned file. (item 2)
        Expanded(
          child: Builder(
            builder: (ctx) {
              final selected = session.selectedPaths;
              // Show every file that was ATTEMPTED this session, not just the
              // current selection — after "Retry failed" narrows the selection
              // to the failed files, the earlier-succeeded ones must still be
              // listed (their checkboxes feed the delete count). (batch3 item 1)
              bool keep(UploadFile f) =>
                  f.status != UploadFileStatus.pending || selected == null || selected.contains(f.localPath);
              final visibleSets = session.uploadSets.where((s) => s.files.any(keep)).toList();
              return ListView.builder(
                itemCount: visibleSets.length,
                itemBuilder: (ctx, i) {
                  final set = visibleSets[i];
                  return _CompletionSetSection(
                    set: set,
                    rootPath: session.directoryPath,
                    selectedPaths: selected,
                    checkedForDeletion: _checkedForDeletion,
                    onToggle: (path, v) => setState(() {
                      if (v) {
                        _checkedForDeletion.add(path);
                      } else {
                        _checkedForDeletion.remove(path);
                      }
                    }),
                  );
                },
              );
            },
          ),
        ),
        // Footer
        const Divider(height: 1),
        SafeArea(
          child: Padding(
            padding: const EdgeInsets.all(16.0),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              children: [
                if (failed > 0) ...[
                  SizedBox(
                    width: double.infinity,
                    child: FilledButton.tonalIcon(
                      onPressed: () => ref.read(importSessionProvider.notifier).retryFailed(),
                      icon: const Icon(Icons.refresh_rounded),
                      label: Text('Retry $failed failed file${failed == 1 ? '' : 's'}'),
                    ),
                  ),
                  const SizedBox(height: 8),
                ],
                if (checkedFiles.isNotEmpty) ...[
                  SizedBox(
                    width: double.infinity,
                    child: OutlinedButton.icon(
                      onPressed: () => _confirmDelete(context, ref, checkedFiles),
                      icon: const Icon(Icons.delete_outline_rounded),
                      label: Text(
                        'Delete ${checkedFiles.length} selected '
                        'file${checkedFiles.length == 1 ? '' : 's'}',
                      ),
                    ),
                  ),
                  const SizedBox(height: 8),
                ],
                if (ref.watch(appConfigProvider.select((c) => c.copyparty.debugMode))) ...[
                  SizedBox(
                    width: double.infinity,
                    child: OutlinedButton.icon(
                      onPressed: () => _shareDiagnosticLog(context, ref),
                      icon: const Icon(Icons.bug_report_outlined),
                      label: const Text('Share diagnostic log'),
                    ),
                  ),
                  const SizedBox(height: 8),
                ],
                // item 3: after a STOP, offer to resume the files that never
                // got uploaded (still pending). Picks up exactly where it left
                // off using the same selection.
                if (stopped && remaining > 0) ...[
                  SizedBox(
                    width: double.infinity,
                    child: FilledButton.icon(
                      onPressed: () => ref.read(importSessionProvider.notifier).resumeUpload(),
                      icon: const Icon(Icons.play_arrow_rounded),
                      label: Text('Resume ($remaining left)'),
                    ),
                  ),
                  const SizedBox(height: 8),
                ],
                SizedBox(
                  width: double.infinity,
                  child: stopped && remaining > 0
                      ? OutlinedButton(
                          onPressed: () {
                            ref.read(importSessionProvider.notifier).reset();
                            Navigator.of(context).pop();
                          },
                          child: const Text('Done'),
                        )
                      : FilledButton(
                          onPressed: () {
                            ref.read(importSessionProvider.notifier).reset();
                            Navigator.of(context).pop();
                          },
                          child: const Text('Done'),
                        ),
                ),
              ],
            ),
          ),
        ),
      ],
    );
  }

  Future<void> _shareDiagnosticLog(BuildContext context, WidgetRef ref) async {
    final logger = ref.read(copypartyLoggerProvider);
    final path = await logger.flush();
    if (!context.mounted) {
      return;
    }
    final box = context.findRenderObject() as RenderBox?;
    await Share.shareXFiles(
      [XFile(path)],
      subject: 'Copyparty diagnostic log',
      sharePositionOrigin: box != null ? box.localToGlobal(Offset.zero) & box.size : null,
    );
  }

  Future<void> _confirmDelete(BuildContext context, WidgetRef ref, List<UploadFile> files) async {
    // Status-driven (Issue 5) with a LIVE re-check right before deleting — we
    // never trust the upload-time flag alone. A file is safe only if it is
    // STILL on the server now with a freshly RE-VALIDATED content hash (the
    // same bar as the cleanup page — not the stale upload-time flag, and not
    // name+size alone), and Immich is satisfied where it applies. The re-check
    // runs against the file's ACTUAL upload folder (mirrored sub-path when FB9
    // "Recreate folder structure" was used), not the flat base path. If the
    // server is unreachable we BLOCK deletion rather than offer a "delete
    // anyway" that loses the only local copy while offline. (Review C1/C2/BLOCKER1)
    final config = ref.read(appConfigProvider).copyparty;
    final uploader = ref.read(copypartyUploaderProvider);
    final staging = ref.read(copypartyStagingProvider);
    final receiptRepo = ref.read(copypartyReceiptRepositoryProvider);
    final verifier = ref.read(savedHashVerifierProvider);
    String password = '';
    try {
      password = await ref.read(copypartyPasswordProvider.future);
    } catch (_) {}
    if (!context.mounted) {
      return;
    }
    final cleanPath = config.uploadPath.replaceAll(RegExp(r'^/+|/+$'), '');
    final base = config.hostUrl.replaceAll(RegExp(r'/+$'), '');

    // Visible progress for the sequential re-verify loop (MEDIUM 5) — on a
    // metered/slow link this is N round-trips + a re-hash each; never freeze
    // the UI silently.
    final progress = ValueNotifier<int>(0);
    unawaited(
      showDialog<void>(
        context: context,
        barrierDismissible: false,
        builder: (ctx) => AlertDialog(
          content: ValueListenableBuilder<int>(
            valueListenable: progress,
            builder: (ctx, done, _) => Row(
              mainAxisSize: MainAxisSize.min,
              children: [
                const SizedBox(width: 20, height: 20, child: CircularProgressIndicator(strokeWidth: 2)),
                const SizedBox(width: 16),
                Expanded(child: Text('Re-verifying $done / ${files.length}…')),
              ],
            ),
          ),
        ),
      ),
    );

    final now = DateTime.now();
    final unsafe = <UploadFile>[];
    bool offline = false;
    for (final f in files) {
      // The folder the file was actually uploaded to (mirrored sub-path under
      // FB9), falling back to the flat base path for legacy uploads.
      final folderUrl = f.uploadFolderUrl ?? '$base/$cleanPath';
      final fileUrl = '$folderUrl/${f.filename}';
      try {
        // Cheap presence first; its failure is the clean "server unreachable"
        // signal (the folder listing itself failed).
        final presence = await uploader.verifyPresence(
          fileUrl: fileUrl,
          filename: f.filename,
          expectedSize: f.sizeBytes,
          password: password,
        );
        if (presence.error != null) {
          offline = true;
          unsafe.add(f);
          progress.value++;
          continue;
        }
        // Reachable → re-validate the content hash (the strong proof). Prefer
        // an existing staged (phone-cached) copy over the ORIGINAL card path —
        // hashing the source here would be slower, require the card to still
        // be inserted, and risk the exact class of USB-unmount access this
        // project has hit before. The staged copy is byte-identical (it's what
        // was actually uploaded) so this is strictly equivalent, never weaker.
        // With a receipt, its saved hashes are used when they still stand for the card file (no read).
        HashedFile? saved;
        try {
          final receipt = await receiptRepo.findByLocalPath(f.localPath);
          if (receipt != null) {
            saved = (await verifier.hashesFor(receipt)).hashed;
          }
        } catch (_) {}
        final stagedCopy = saved == null ? await staging.findValidStaged(f.localPath) : null;
        final v = await uploader.verifyHash(
          fileUrl: fileUrl,
          localPath: stagedCopy?.path ?? f.localPath,
          password: password,
          base: presence,
          now: now,
          hashed: saved,
        );
        final liveSafe = v.copypartyVerifiedAt(now) && (!f.needsImmich || f.immichConfirmed);
        if (!liveSafe) {
          unsafe.add(f);
        }
      } catch (_) {
        offline = true;
        unsafe.add(f);
      }
      progress.value++;
    }
    if (context.mounted) {
      Navigator.of(context, rootNavigator: true).pop();
    }
    progress.dispose();
    if (!context.mounted) {
      return;
    }

    final bool? confirm;
    if (offline) {
      // Can't prove the server has the files → never offer "delete anyway".
      await showDialog<void>(
        context: context,
        builder: (ctx) => AlertDialog(
          title: const Text("Can't reach copyparty"),
          content: const Text(
            'The server could not be reached, so these files cannot be confirmed '
            'as safely stored. Deletion is blocked — try again when online.',
          ),
          actions: [TextButton(onPressed: () => Navigator.pop(ctx), child: const Text('OK'))],
        ),
      );
      return;
    } else if (unsafe.isEmpty) {
      confirm = await showDialog<bool>(
        context: context,
        builder: (ctx) => AlertDialog(
          title: Text(
            'Delete ${files.length} source '
            'file${files.length == 1 ? '' : 's'}?',
          ),
          content: const Text(
            'All selected files are confirmed on copyparty (and in Immich where '
            'applicable). This frees space on the memory card and cannot be undone.',
          ),
          actions: [
            TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('Cancel')),
            FilledButton(onPressed: () => Navigator.pop(ctx, true), child: Text('Delete all ${files.length}')),
          ],
        ),
      );
    } else {
      confirm = await showDialog<bool>(
        context: context,
        builder: (ctx) => AlertDialog(
          title: const Text('Some files not confirmed'),
          content: Text(
            '${unsafe.length} of ${files.length} selected '
            'file${files.length == 1 ? '' : 's'} could not be confirmed as safely '
            'stored. Deleting them risks data loss. Delete anyway?',
          ),
          actions: [
            TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('Cancel')),
            FilledButton(
              style: FilledButton.styleFrom(backgroundColor: ctx.colorScheme.error),
              onPressed: () => Navigator.pop(ctx, true),
              child: const Text('Delete anyway'),
            ),
          ],
        ),
      );
    }

    if (confirm == true) {
      int deleted = 0;
      for (final file in files) {
        try {
          await File(file.localPath).delete();
          deleted++;
        } catch (_) {}
      }
      if (context.mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
            content: Text(
              'Deleted $deleted / ${files.length} '
              'file${files.length == 1 ? '' : 's'}',
            ),
          ),
        );
      }
    }
  }
}

class _StatChip extends StatelessWidget {
  final IconData icon;
  final String label;
  final bool ok;
  const _StatChip({required this.icon, required this.label, required this.ok});

  @override
  Widget build(BuildContext context) {
    final color = ok ? context.colorScheme.primary : context.colorScheme.error;
    return Row(
      mainAxisSize: MainAxisSize.min,
      children: [
        Icon(icon, size: 14, color: color),
        const SizedBox(width: 4),
        Text(label, style: context.textTheme.labelSmall?.copyWith(color: color)),
      ],
    );
  }
}

class _CompletionSetSection extends StatelessWidget {
  final UploadSet set;
  final String? rootPath;
  final Set<String>? selectedPaths;
  final Set<String> checkedForDeletion;
  final void Function(String, bool) onToggle;

  const _CompletionSetSection({
    required this.set,
    required this.rootPath,
    required this.selectedPaths,
    required this.checkedForDeletion,
    required this.onToggle,
  });

  @override
  Widget build(BuildContext context) {
    final relPath = _relPathUtil(rootPath, set.directoryPath);
    // Keep every attempted file visible (matches the parent's keep()) so a
    // retry-narrowed selection can't hide succeeded-but-checked rows. (item 1)
    final files = set.files
        .where(
          (f) => f.status != UploadFileStatus.pending || selectedPaths == null || selectedPaths!.contains(f.localPath),
        )
        .toList();
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Padding(
          padding: const EdgeInsets.fromLTRB(16, 12, 16, 4),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(set.displayName, style: context.textTheme.labelLarge?.copyWith(fontWeight: FontWeight.w600)),
              if (relPath.isNotEmpty)
                Text(
                  relPath,
                  style: context.textTheme.bodySmall?.copyWith(
                    color: context.colorScheme.onSurface.withValues(alpha: 0.5),
                    fontFamily: 'monospace',
                  ),
                  overflow: TextOverflow.ellipsis,
                ),
              _DestFolderLine(set: set),
            ],
          ),
        ),
        ...files.map(
          (f) => _CompletionFileTile(
            file: f,
            checked: checkedForDeletion.contains(f.localPath),
            onToggle: (v) => onToggle(f.localPath, v),
          ),
        ),
        const Divider(height: 8),
      ],
    );
  }
}

class _CompletionFileTile extends StatelessWidget {
  final UploadFile file;
  final bool checked;
  final void Function(bool) onToggle;

  const _CompletionFileTile({required this.file, required this.checked, required this.onToggle});

  @override
  Widget build(BuildContext context) {
    final cpOk = file.copypartyConfirmed;
    final imOk = file.immichConfirmed;
    final failed = file.status == UploadFileStatus.failed;
    // Not-attempted rows: unselected (pending) or user-skipped (batch3 item 6).
    final skipped = file.status == UploadFileStatus.pending || file.status == UploadFileStatus.skipped;

    Widget cpIcon = const SizedBox.shrink();
    if (file.needsCopyparty) {
      if (cpOk) {
        cpIcon = const Icon(Icons.cloud_done_rounded, size: 16, color: Colors.green);
      } else if (failed || (!skipped && !cpOk)) {
        cpIcon = Icon(Icons.cloud_off_rounded, size: 16, color: context.colorScheme.error);
      } else {
        cpIcon = Icon(Icons.cloud_outlined, size: 16, color: context.colorScheme.onSurface.withValues(alpha: 0.3));
      }
    }

    Widget imIcon = const SizedBox.shrink();
    if (file.needsImmich) {
      if (imOk) {
        imIcon = const Icon(Icons.photo_library_rounded, size: 16, color: Colors.green);
      } else if (failed || (!skipped && !imOk)) {
        imIcon = Icon(Icons.image_not_supported_rounded, size: 16, color: context.colorScheme.error);
      } else {
        imIcon = Icon(
          Icons.photo_library_outlined,
          size: 16,
          color: context.colorScheme.onSurface.withValues(alpha: 0.3),
        );
      }
    }

    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        ListTile(
          dense: true,
          contentPadding: const EdgeInsets.only(left: 8, right: 16),
          leading: Checkbox(value: checked, onChanged: (v) => onToggle(v ?? false)),
          title: Text(
            file.filename,
            style: context.textTheme.bodyMedium?.copyWith(
              color: skipped ? context.colorScheme.onSurface.withValues(alpha: 0.4) : null,
            ),
          ),
          subtitle: skipped
              ? Text(
                  'Skipped',
                  style: context.textTheme.bodySmall?.copyWith(
                    color: context.colorScheme.onSurface.withValues(alpha: 0.3),
                  ),
                )
              : Builder(
                  builder: (_) {
                    final immichGood = !file.needsImmich || imOk;
                    final good = !failed && cpOk && immichGood;
                    // item 2: every uploaded block shows time + average, read
                    // from the model so it's present even after list recycling.
                    final timing = _doneTimingSuffix(file);
                    final timingSuffix = (good && timing != null) ? ' · $timing' : '';
                    final text = file.alreadyOnServer
                        ? 'already on server · hash verified'
                        : failed
                        ? 'not confirmed'
                        : cpOk
                        ? (file.needsImmich
                              ? (imOk ? 'copyparty ✓ · Immich ✓$timingSuffix' : 'copyparty ✓ · Immich missing')
                              : 'copyparty ✓ (hash verified)$timingSuffix')
                        : 'not confirmed';
                    final folder = _folderDisplay(file.uploadFolderUrl);
                    return Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          text,
                          style: context.textTheme.bodySmall?.copyWith(
                            color: good ? Colors.green : context.colorScheme.error,
                          ),
                        ),
                        if (folder != null)
                          Row(
                            children: [
                              Icon(
                                Icons.folder_outlined,
                                size: 12,
                                color: context.colorScheme.onSurface.withValues(alpha: 0.5),
                              ),
                              const SizedBox(width: 4),
                              Expanded(
                                child: Text(
                                  folder,
                                  maxLines: 1,
                                  overflow: TextOverflow.ellipsis,
                                  style: context.textTheme.labelSmall?.copyWith(
                                    color: context.colorScheme.onSurface.withValues(alpha: 0.6),
                                  ),
                                ),
                              ),
                            ],
                          ),
                      ],
                    );
                  },
                ),
          trailing: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              cpIcon,
              if (file.needsImmich) ...[const SizedBox(width: 6), imIcon],
              const SizedBox(width: 8),
              Text(formatHumanReadableBytes(file.sizeBytes, 1), style: context.textTheme.bodySmall),
            ],
          ),
        ),
        if (failed && file.errorMessage != null)
          Padding(
            padding: const EdgeInsets.fromLTRB(56, 0, 16, 4),
            child: SelectableText(
              file.errorMessage!,
              style: context.textTheme.bodySmall?.copyWith(color: context.colorScheme.error),
            ),
          ),
        if (file.sourceNote != null)
          Padding(
            padding: const EdgeInsets.fromLTRB(56, 0, 16, 4),
            child: Text(file.sourceNote!, style: context.textTheme.bodySmall),
          ),
      ],
    );
  }
}

/// Relative folder shown in the picker/completion — INCLUDES the picked root
/// folder's own name so it matches where the file lands on the server under
/// FB9 (e.g. root "trips" + subfolder "city walk" → "trips/city
/// walk"). (item 4)
/// The server folder a group goes to (its automatic folder, or the original folder of a re-upload), shown under
/// the card folder on the progress and completion screens. Nothing when the group uses the plain upload path.
class _DestFolderLine extends StatelessWidget {
  final UploadSet set;
  const _DestFolderLine({required this.set});

  @override
  Widget build(BuildContext context) {
    final path = set.files.map((f) => f.uploadPathOverride).whereType<String>().firstOrNull;
    final name = path?.split('/').where((p) => p.isNotEmpty).lastOrNull;
    if (name == null) {
      return const SizedBox.shrink();
    }
    final color = context.colorScheme.primary;
    return Row(
      children: [
        Icon(Icons.subdirectory_arrow_right_rounded, size: 14, color: color),
        const SizedBox(width: 4),
        Flexible(
          child: Text(
            '/$name',
            style: context.textTheme.labelSmall?.copyWith(color: color, fontWeight: FontWeight.w600),
            overflow: TextOverflow.ellipsis,
          ),
        ),
      ],
    );
  }
}

String _relPathUtil(String? root, String? dir) {
  if (dir == null) {
    return '';
  }
  if (root == null) {
    return dir.split('/').last;
  }
  final rootName = root.split('/').where((s) => s.isNotEmpty).isEmpty
      ? ''
      : root.split('/').where((s) => s.isNotEmpty).last;
  if (dir == root) {
    return rootName;
  }
  if (dir.startsWith('$root/')) {
    final rel = dir.substring(root.length + 1);
    return rootName.isEmpty ? rel : '$rootName/$rel';
  }
  return dir.split('/').last;
}

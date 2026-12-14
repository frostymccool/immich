import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:immich_mobile/domain/models/copyparty/copyparty_models.dart';
import 'package:immich_mobile/services/copyparty/copyparty_file_pairer.dart';

FileInfo _f(String name, {String dir = '/sd/DCIM/360 18th oct', int size = 1000}) =>
    FileInfo(path: '$dir/$name', name: name, sizeBytes: size, lastModifiedMs: 0);

List<String> _names(UploadSet s) => s.files.map((f) => f.filename).toList()..sort();

const _mp4Head = [0, 0, 0, 20, 0x66, 0x74, 0x79, 0x70, 0x69, 0x73, 0x6f, 0x6d, 0, 0, 2, 0, 0x69, 0x73, 0x6f, 0x6d];

void main() {
  const pairer = CopypartyFilePairer();

  group('Insta360 clips', () {
    test('LRV preview and INSV recording of the same capture form ONE set despite different type fields', () {
      final sets = pairer.pairFiles([_f('VID_20261018_072236_00_004.insv'), _f('LRV_20261018_072236_01_004.lrv')]);
      expect(sets, hasLength(1));
      expect(_names(sets.single), ['LRV_20261018_072236_01_004.lrv', 'VID_20261018_072236_00_004.insv']);
    });

    test('both lenses (00 and 10) and the preview all land in the same set', () {
      final sets = pairer.pairFiles([
        _f('VID_20261018_072236_00_004.insv'),
        _f('VID_20261018_072236_10_004.insv'),
        _f('LRV_20261018_072236_01_004.lrv'),
      ]);
      expect(sets, hasLength(1));
      expect(sets.single.files, hasLength(3));
    });

    test('different sequence numbers stay separate captures', () {
      final sets = pairer.pairFiles([
        _f('VID_20261018_072236_00_003.insv'),
        _f('LRV_20261018_072236_01_003.lrv'),
        _f('VID_20261018_072236_00_004.insv'),
        _f('LRV_20261018_072236_01_004.lrv'),
      ]);
      expect(sets, hasLength(2));
      expect(sets.map((s) => s.files.length), everyElement(2));
    });

    test('different recording times stay separate even with the same sequence number', () {
      final sets = pairer.pairFiles([
        _f('VID_20261018_072236_00_004.insv'),
        _f('LRV_20261018_072236_01_004.lrv'),
        _f('VID_20261018_091500_00_004.insv'),
        _f('LRV_20261018_091500_01_004.lrv'),
      ]);
      expect(sets, hasLength(2));
    });

    test('photos (IMG_ .insp) pair with their other-lens file too', () {
      final sets = pairer.pairFiles([_f('IMG_20261018_072236_00_001.insp'), _f('IMG_20261018_072236_10_001.insp')]);
      expect(sets, hasLength(1));
      expect(sets.single.files, hasLength(2));
    });

    test('same capture in different folders is not merged', () {
      final sets = pairer.pairFiles([
        _f('VID_20261018_072236_00_004.insv', dir: '/sd/a'),
        _f('LRV_20261018_072236_01_004.lrv', dir: '/sd/b'),
      ]);
      expect(sets, hasLength(2));
    });
  });

  group('existing behaviour is unchanged', () {
    test('DJI/GoPro style LRV_x + VID_x still pair by stem', () {
      final sets = pairer.pairFiles([_f('LRV_0001.lrv'), _f('VID_0001.mp4')]);
      expect(sets, hasLength(1));
      expect(sets.single.files, hasLength(2));
    });

    test('XMP sidecars join their photo and are matched to it', () {
      final sets = pairer.pairFiles([
        _f('DSC_0042.JPG'),
        _f('DSC_0042.NEF'),
        _f('DSC_0042.NEF.xmp'),
        _f('P1010001.ORF'),
        _f('P1010001.xmp'),
      ]);
      expect(sets, hasLength(2));
      final nikon = sets.firstWhere((s) => s.files.any((f) => f.filename == 'DSC_0042.NEF'));
      expect(nikon.files, hasLength(3));
      UploadFile named(UploadSet s, String n) => s.files.firstWhere((f) => f.filename == n);
      expect(
        CopypartyFilePairer.xmpSidecarFor(nikon.files, named(nikon, 'DSC_0042.NEF'))?.filename,
        'DSC_0042.NEF.xmp',
      );
      expect(
        CopypartyFilePairer.xmpSidecarFor(nikon.files, named(nikon, 'DSC_0042.JPG')),
        isNull,
        reason: 'DSC_0042.NEF.xmp belongs to the NEF only',
      );
      final oly = sets.firstWhere((s) => s.files.any((f) => f.filename == 'P1010001.ORF'));
      expect(CopypartyFilePairer.xmpSidecarFor(oly.files, named(oly, 'P1010001.ORF'))?.filename, 'P1010001.xmp');
    });

    test('hidden files and folders are ignored', () {
      expect(pairer.pairFiles([_f('._DSC_0042.JPG'), _f('x.jpg', dir: '/sd/.thumbnails')]), isEmpty);
    });

    test('a lone side file (not a photo or video) does not create a set', () {
      expect(pairer.pairFiles([_f('DJI_0001.SRT')]), isEmpty);
    });

    test('photos and videos from other cameras are picked up without being trigger types', () {
      final sets = pairer.pairFiles([
        _f('DJI_20261025123456_0001_D.MP4'),
        _f('DJI_20261025123456_0001_D.SRT'),
        _f('DJI_20261025123456_0001_D.LRF'),
        _f('DSC_0042.JPG'),
        _f('DSC_0042.NEF'),
        _f('P1010001.ORF'),
        _f('VID_20261018_072236_00_004.mp4'),
      ]);
      final groups = sets.map((s) => (s.files.map((f) => f.filename).toList()..sort()).join(' + ')).toList();
      expect(groups, hasLength(4));
      expect(
        groups,
        containsAll([
          'DJI_20261025123456_0001_D.LRF + DJI_20261025123456_0001_D.MP4 + DJI_20261025123456_0001_D.SRT',
          'DSC_0042.JPG + DSC_0042.NEF',
          'P1010001.ORF',
          'VID_20261018_072236_00_004.mp4',
        ]),
      );
    });

    test('normalise: non-Insta360 names keep the old prefix stripping', () {
      expect(pairer.normalise('LRV_0001.lrv'), '0001');
      expect(pairer.normalise('IMG_1234.JPG'), 'img_1234');
    });

    test('normalise: Insta360 names drop the type/lens field', () {
      expect(pairer.normalise('VID_20261018_072236_00_004.insv'), '20261018_072236_004');
      expect(pairer.normalise('LRV_20261018_072236_01_004.lrv'), '20261018_072236_004');
    });
  });

  group('cameras whose originals Immich does not take', () {
    // Bug: a card with only a DJI Osmo 360 recording (.OSV + .LRF) showed "No new files found in that folder".
    test('a DJI Osmo 360 .OSV recording and its .LRF preview form one set, copyparty only', () {
      final sets = pairer.pairFiles([
        _f('CAM_20261127021113_0001_D.OSV', dir: '/sd/DCIM/CAM_001'),
        _f('CAM_20261127021113_0001_D.LRF', dir: '/sd/DCIM/CAM_001'),
      ]);
      expect(sets, hasLength(1));
      expect(_names(sets.single), ['CAM_20261127021113_0001_D.LRF', 'CAM_20261127021113_0001_D.OSV']);
      for (final f in sets.single.files) {
        expect(f.destination, UploadDestination.copypartyOnly);
        expect(f.isNativeImmichFile, isFalse);
      }
    });

    test('a GoPro MAX .360 recording is picked up too', () {
      final sets = pairer.pairFiles([_f('GS010123.360', dir: '/sd/DCIM/100GOPRO')]);
      expect(sets.single.files.single.filename, 'GS010123.360');
    });

    test('a lone .LRF preview is still skipped', () {
      expect(pairer.pairFiles([_f('CAM_20261127021113_0002_D.LRF')]), isEmpty);
    });
  });

  group('Add folders says why nothing new was found', () {
    // Bug: a card folder showed only "No new files found in that folder" with no way to tell whether the folder
    // could not be read, held no camera files, or was already in the import.
    late Directory tmp;
    setUp(() => tmp = Directory.systemTemp.createTempSync('cp_scan_report_'));
    tearDown(() => tmp.deleteSync(recursive: true));

    test('a folder the app cannot open', () async {
      final r = await pairer.scanDirectoryWithReport('${tmp.path}/missing');
      expect(r.report.exists, isFalse);
      expect(r.report.emptyReason, contains('could not open'));
    });

    test('a folder with no files the app can see', () async {
      final r = await pairer.scanDirectoryWithReport(tmp.path);
      expect(r.report.listed, 0);
      expect(r.report.emptyReason, contains('found no files'));
    });

    test('files that are not camera footage name their types', () async {
      File('${tmp.path}/notes.txt').writeAsStringSync('x');
      File('${tmp.path}/CAM_20261127021113_0002_D.LRF').writeAsBytesSync(_mp4Head);
      final r = await pairer.scanDirectoryWithReport(tmp.path);
      expect(r.sets, isEmpty);
      expect(r.report.emptyReason, allOf(contains('2 files'), contains('lrf'), contains('txt')));
    });

    test('everything already in this import', () async {
      File('${tmp.path}/CAM_20261127021113_0001_D.OSV').writeAsBytesSync(_mp4Head);
      final r = await pairer.scanDirectoryWithReport(tmp.path);
      expect(r.report.grouped, 1);
      expect(r.report.withAlreadyQueued(1).emptyReason, contains('already in this import'));
    });
  });

  group('files named like footage but not photos or videos are left out', () {
    // Bug: the Insta360 app's cache holds thumbnails named like real captures (VID_…_028.insv, IMG_…_031.insp),
    // all 467712 / 459360 bytes of raw pixels. They were imported as footage and made wrong folders
    // ("2026-10-23 X4", "… Camera").
    late Directory tmp;
    setUp(() => tmp = Directory.systemTemp.createTempSync('cp_not_media_'));
    tearDown(() => tmp.deleteSync(recursive: true));

    final pixels = List<int>.generate(64, (i) => (i * 37 + 11) & 0xff);

    test('the header rules', () {
      expect(CopypartyFilePairer.headerMatches('insv', _mp4Head), isTrue);
      expect(CopypartyFilePairer.headerMatches('osv', [0, 0, 0, 8, ...'mdat'.codeUnits]), isTrue);
      expect(CopypartyFilePairer.headerMatches('mov', [0, 0, 0, 8, ...'wide'.codeUnits]), isTrue);
      expect(CopypartyFilePairer.headerMatches('insv', pixels), isFalse);
      expect(CopypartyFilePairer.headerMatches('insp', [0xFF, 0xD8, 0xFF, 0xE1]), isTrue);
      expect(CopypartyFilePairer.headerMatches('insp', pixels), isFalse);
      expect(CopypartyFilePairer.headerMatches('dng', [0x49, 0x49, 42, 0]), isTrue);
      expect(CopypartyFilePairer.headerMatches('orf', [0x49, 0x49, 0x52, 0x4f]), isTrue);
      expect(CopypartyFilePairer.headerMatches('nef', [0x4d, 0x4d, 0, 42]), isTrue);
      expect(CopypartyFilePairer.headerMatches('nef', pixels), isFalse);
      expect(CopypartyFilePairer.headerMatches('mp4', const []), isFalse);
      // No rule: never judged.
      expect(CopypartyFilePairer.headerMatches('srt', pixels), isNull);
      expect(CopypartyFilePairer.headerMatches('png', pixels), isNull);
    });

    test('thumbnail stubs are left out and named; the real files beside them are kept', () async {
      File('${tmp.path}/VID_20261023_130457_00_028.insv').writeAsBytesSync(pixels);
      File('${tmp.path}/IMG_20261023_130500_00_031.insp').writeAsBytesSync(pixels);
      File('${tmp.path}/VID_20261023_140000_00_029.insv').writeAsBytesSync([..._mp4Head, ...pixels]);
      final r = await pairer.scanDirectoryWithReport(tmp.path);
      expect(r.sets.expand((s) => s.files).map((f) => f.filename), ['VID_20261023_140000_00_029.insv']);
      expect(r.report.notMedia.map((p) => p.split('/').last).toSet(), {
        'VID_20261023_130457_00_028.insv',
        'IMG_20261023_130500_00_031.insp',
      });
      expect(r.report.leftOutNote, allOf(contains('2 files were left out'), contains('not a photo or video')));
      expect(r.report.logLine, contains('notMedia=2'));
    });

    test('a folder of only stubs says why it is empty', () async {
      File('${tmp.path}/VID_20261023_130457_00_028.insv').writeAsBytesSync(pixels);
      final r = await pairer.scanDirectoryWithReport(tmp.path);
      expect(r.sets, isEmpty);
      expect(r.report.emptyReason, contains('1 file was left out'));
    });

    test('types without a rule and hidden files are not read or reported', () async {
      File('${tmp.path}/GX010123.SRT').writeAsBytesSync(pixels);
      File('${tmp.path}/._VID_20261023_130457_00_028.insv').writeAsBytesSync(pixels);
      final r = await pairer.scanDirectoryWithReport(tmp.path);
      expect(r.report.notMedia, isEmpty);
      expect(r.report.leftOutNote, isNull);
    });
  });
}

import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:moonfin/direct_iptv/models.dart';
import 'package:moonfin/ui/screens/livetv/direct_guide_layout.dart';
import 'package:moonfin/ui/screens/livetv/direct_iptv_guide_screen.dart';

final _png = base64Decode(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
);

DirectChannel _channel({String? logoUrl}) {
  return DirectChannel(
    id: 'espn',
    sourceId: 'src',
    name: 'ESPN',
    number: '12',
    streamUrl: 'http://example.test/espn',
    logoUrl: logoUrl,
  );
}

DirectProgram _program({String? imageUrl}) {
  return DirectProgram(
    id: 'game',
    channelKey: 'espn',
    title: 'Monday Night Football',
    episodeTitle: 'Chiefs at Bills',
    overview: 'A late window that should stay on the plate.',
    seasonNumber: 1,
    episodeNumber: 4,
    year: 2024,
    rating: 8.1,
    categories: const ['Sports'],
    actors: const ['Joe Buck'],
    imageUrl: imageUrl,
    start: DateTime(2026, 11, 27, 20),
    end: DateTime(2026, 11, 27, 23),
  );
}

Future<HttpServer> _images() async {
  final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
  server.listen((request) {
    request.response.headers.contentType = ContentType('image', 'png');
    request.response.add(_png);
    request.response.close();
  });
  return server;
}

String? _networkUrl(ImageProvider provider) {
  final image = provider is ResizeImage ? provider.imageProvider : provider;
  return image is NetworkImage ? image.url : null;
}

List<String> _networkUrls(WidgetTester tester) {
  return [
    for (final image in tester.widgetList<Image>(find.byType(Image)))
      ?_networkUrl(image.image),
  ];
}

Future<void> _pump(
  WidgetTester tester, {
  required Widget child,
  Size size = const Size(1280, 720),
}) async {
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1;
  addTearDown(tester.view.reset);
  await tester.pumpWidget(MaterialApp(home: Scaffold(body: child)));
  await tester.pump();
}

void main() {
  late HttpServer server;
  late String logoUrl;
  late String stillUrl;

  setUpAll(() async {
    server = await _images();
    final root = 'http://127.0.0.1:${server.port}';
    logoUrl = '$root/logo.png';
    stillUrl = '$root/still.png';
  });

  tearDownAll(() => server.close(force: true));

  testWidgets('guide header is logo left, metadata right, and has no preview', (
    tester,
  ) async {
    var plays = 0;
    var records = 0;
    final program = _program(imageUrl: stillUrl);
    await _pump(
      tester,
      child: DirectGuideHeader(
        compact: false,
        channel: _channel(logoUrl: logoUrl),
        program: program,
        now: DateTime(2026, 11, 27, 20, 30),
        recording: false,
        onPlay: () => plays++,
        onToggleRecord: () => records++,
      ),
    );

    expect(find.text('LIVE'), findsNothing);
    expect(
      find.byWidgetPredicate(
        (widget) =>
            widget.runtimeType.toString().contains('DirectIptvPreviewPlayer'),
      ),
      findsNothing,
    );
    expect(find.byKey(const ValueKey('direct-guide-preview')), findsNothing);
    expect(find.text('12  ESPN'), findsOneWidget);
    expect(find.text('Monday Night Football'), findsOneWidget);
    expect(find.textContaining('Chiefs at Bills'), findsOneWidget);
    expect(find.textContaining('S01E04'), findsOneWidget);
    expect(find.text('2024 · 8.1 · Sports'), findsOneWidget);
    expect(
      find.textContaining(directProgramTimeRange(program)),
      findsOneWidget,
    );
    expect(find.textContaining('3 hr'), findsOneWidget);
    expect(
      find.text('A late window that should stay on the plate.'),
      findsOneWidget,
    );
    expect(find.text('Joe Buck'), findsOneWidget);
    expect(find.text('Record'), findsOneWidget);
    expect(find.text('Sports'), findsWidgets);

    final logo = tester.getRect(find.byKey(const Key('direct-guide-logo')));
    final copy = tester.getRect(find.byKey(const Key('direct-guide-copy')));
    final art = tester.getRect(find.byKey(const Key('direct-guide-art')));
    expect(logo.right, lessThanOrEqualTo(copy.left));
    expect(art.left, greaterThanOrEqualTo(copy.right));
    expect(
      find.ancestor(
        of: find.byKey(const Key('direct-guide-hero')),
        matching: find.byType(ExcludeFocus),
      ),
      findsOneWidget,
    );

    final urls = _networkUrls(tester);
    expect(urls.where((url) => url == logoUrl), hasLength(1));
    expect(urls.where((url) => url == stillUrl), hasLength(1));

    await tester.tap(find.byKey(const Key('direct-guide-logo')));
    await tester.pump();
    expect(plays, 1);
    expect(records, 0);

    await tester.tap(find.text('Record'));
    await tester.pump();
    expect(plays, 1);
    expect(records, 1);
  });

  testWidgets(
    'a programme icon that is the channel logo is not painted twice',
    (tester) async {
      await _pump(
        tester,
        child: DirectGuideHeader(
          compact: false,
          channel: _channel(logoUrl: logoUrl),
          program: _program(imageUrl: logoUrl),
          now: DateTime(2026, 11, 27, 20, 30),
          recording: false,
        ),
      );

      expect(find.byKey(const Key('direct-guide-art')), findsNothing);
      expect(_networkUrls(tester), [logoUrl]);
    },
  );

  testWidgets('a narrow guide stacks the logo above the text and skips video', (
    tester,
  ) async {
    await _pump(
      tester,
      size: const Size(360, 640),
      child: SizedBox(
        width: 320,
        child: DirectGuideHeader(
          compact: true,
          channel: _channel(logoUrl: logoUrl),
          program: _program(imageUrl: stillUrl),
          now: DateTime(2026, 11, 27, 20, 30),
          recording: false,
        ),
      ),
    );

    expect(find.text('LIVE'), findsNothing);
    expect(
      find.byWidgetPredicate(
        (widget) =>
            widget.runtimeType.toString().contains('DirectIptvPreviewPlayer'),
      ),
      findsNothing,
    );
    final logo = tester.getRect(find.byKey(const Key('direct-guide-logo')));
    final copy = tester.getRect(find.byKey(const Key('direct-guide-copy')));
    expect(logo.bottom, lessThanOrEqualTo(copy.top));
  });

  testWidgets('empty guide fields are left off the plate', (tester) async {
    await _pump(
      tester,
      child: DirectGuideHeader(
        compact: false,
        channel: const DirectChannel(
          id: 'news',
          sourceId: 'src',
          name: 'News',
          streamUrl: 'http://example.test/news',
        ),
        program: DirectProgram(
          id: 'p',
          channelKey: 'news',
          title: 'Evening News',
          start: DateTime(2026, 11, 27, 18),
          end: DateTime(2026, 11, 27, 18, 30),
        ),
        now: DateTime(2026, 11, 27, 18, 10),
        recording: false,
      ),
    );

    expect(find.text('News'), findsOneWidget);
    expect(find.text('Evening News'), findsOneWidget);
    expect(find.textContaining('S0'), findsNothing);
    expect(find.byKey(const Key('direct-guide-art')), findsNothing);
    expect(find.byType(Image), findsNothing);
    expect(find.byIcon(Icons.tv), findsOneWidget);
  });
}

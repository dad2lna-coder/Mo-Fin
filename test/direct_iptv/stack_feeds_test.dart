import 'package:flutter_test/flutter_test.dart';
import 'package:moonfin/direct_iptv/direct_iptv_client.dart';
import 'package:moonfin/direct_iptv/stack_feeds.dart';

class _Call {
  final String method;
  final Uri url;
  final String? body;

  const _Call(this.method, this.url, this.body);
}

class _Transport extends DirectIptvTransport {
  _Transport(this.handler);

  final DirectIptvHttpResult Function(_Call call) handler;
  final calls = <_Call>[];

  @override
  Future<DirectIptvHttpResult> get(
    Uri url,
    Map<String, String> headers, {
    Duration timeout = const Duration(seconds: 20),
  }) {
    return send('GET', url, headers, timeout: timeout);
  }

  @override
  Future<DirectIptvHttpResult> send(
    String method,
    Uri url,
    Map<String, String> headers, {
    Object? body,
    Duration timeout = const Duration(seconds: 20),
  }) async {
    final call = _Call(method, url, body?.toString());
    calls.add(call);
    return handler(call);
  }
}

void main() {
  test('stack slug comes from the stack playlist and nowhere else', () {
    expect(
      directStackSlug(
        'https://dad2lna.duckdns.org:8443/mofin/free/s/stack-cnn.m3u8',
      ),
      'cnn',
    );
    expect(
      directStackSlug(
        'http://192.168.1.119:3004/mofin/free/s/stack-abc-news.m3u8?rec=1',
      ),
      'abc-news',
    );
    expect(
      directStackSlug('/mofin/free/s/stack-Local_1.m3u8#live'),
      'Local_1',
    );
    expect(
      directStackSlug(
        'https://example/mofin/free/s/plu-1.m3u8',
      ),
      isNull,
    );
    expect(directStackSlug('https://example/stack-cnn.m3u8'), isNull);
    expect(directStackSlug('/mofin/free/s/stack-.m3u8'), isNull);
    expect(directStackSlug(''), isNull);
  });

  test('feed list parsing keeps provider, name, play url, and primary', () {
    const body = '''
[
  {"memberId":"stvp-2","provider":"Samsung TV Plus","name":"News Samsung","playUrl":"https://tv.example/mofin/free/s/stvp-2.m3u8","isPrimary":true},
  {"memberId":"plu-1","provider":"Pluto","name":"plu-1","playUrl":"https://tv.example/mofin/free/s/plu-1.m3u8","isPrimary":false}
]
''';
    final feeds = parseStackFeeds(body);
    expect(feeds, hasLength(2));
    expect(feeds.first.memberId, 'stvp-2');
    expect(feeds.first.provider, 'Samsung TV Plus');
    expect(feeds.first.isPrimary, isTrue);
    expect(stackFeedLabel(feeds.first), 'Samsung TV Plus · News Samsung · primary');
    expect(stackProviderName(feeds[1]), 'Pluto');
    expect(stackFeedLabel(feeds[1]), 'Pluto');
    expect(primaryStackMember(feeds)?.memberId, 'stvp-2');
    expect(parseStackFeeds('not json'), isEmpty);
    expect(parseStackFeeds('{"nope":true}'), isEmpty);
  });

  test('picking a feed saves the primary and reloads the stack url', () async {
    final transport = _Transport((call) {
      if (call.method == 'PUT') return const DirectIptvHttpResult(204, '');
      return const DirectIptvHttpResult(
        200,
        '[{"memberId":"plu-1","provider":"Pluto","name":"CNN","playUrl":"https://tv.example/a.m3u8","isPrimary":true}]',
      );
    });
    final client = StackFeedClient(
      transport: transport,
      baseUrl: 'https://jellyfin.example/jellyfin',
      headers: const {'Authorization': 'MediaBrowser Token="t"'},
    );
    const stackUrl =
        'https://dad2lna.duckdns.org:8443/mofin/free/s/stack-cnn.m3u8';

    final plan = await commitStackPrimary(
      client: client,
      slug: 'cnn',
      memberId: 'plu-1',
      stackUrl: stackUrl,
      nonce: 1,
    );

    expect(plan.saved, isTrue);
    expect(plan.streamUrl, '$stackUrl?mofin_primary=1');
    expect(directStackSlug(plan.streamUrl), 'cnn');
    expect(transport.calls, hasLength(1));
    expect(transport.calls.single.method, 'PUT');
    expect(
      transport.calls.single.url.path,
      '/jellyfin/Moonfin/LiveTv/Direct/Stacks/cnn/Primary',
    );
    expect(transport.calls.single.body, '{"memberId":"plu-1"}');

    final again = await commitStackPrimary(
      client: client,
      slug: 'cnn',
      memberId: 'rok-9',
      stackUrl: stackUrl,
      nonce: 2,
    );
    expect(again.streamUrl, '$stackUrl?mofin_primary=2');
  });

  test('a failed save keeps the stream that is already playing', () async {
    final transport = _Transport(
      (_) => const DirectIptvHttpResult(502, 'down'),
    );
    final client = StackFeedClient(
      transport: transport,
      baseUrl: 'http://jellyfin.local',
      headers: const {'Authorization': 'MediaBrowser Token="t"'},
    );
    const stackUrl = 'https://tv.example/mofin/free/s/stack-news.m3u8?rec=1';

    final plan = await commitStackPrimary(
      client: client,
      slug: 'news',
      memberId: 'plex-3',
      stackUrl: stackUrl,
      nonce: 4,
    );

    expect(plan.saved, isFalse);
    expect(plan.streamUrl, isNull);
    expect(transport.calls.single.method, 'PUT');
    expect(transport.calls.single.url.path, endsWith('/Stacks/news/Primary'));
  });

  test('busting a url that already has a query replaces the same key', () {
    expect(
      bustStackStreamUrl(
        'https://tv.example/mofin/free/s/stack-cnn.m3u8?rec=1&mofin_primary=1',
        nonce: 3,
      ),
      'https://tv.example/mofin/free/s/stack-cnn.m3u8?rec=1&mofin_primary=3',
    );
    expect(
      bustStackStreamUrl('https://tv.example/s/stack-cnn.m3u8', nonce: 0),
      'https://tv.example/s/stack-cnn.m3u8',
    );
  });
}

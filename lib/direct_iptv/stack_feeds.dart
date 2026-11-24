import 'dart:convert';

import 'direct_iptv_client.dart';

/// `/mofin/free/s/stack-<slug>.m3u8`, absolute or relative, with an optional
/// query or fragment. Anything else is not a stack channel.
final directStackSlugPattern = RegExp(
  r'/mofin/free/s/stack-([A-Za-z0-9._-]+)\.m3u8(?=$|[?#])',
  caseSensitive: false,
);

/// The slug from a stack playlist URL, or null when [streamUrl] is a single feed.
String? directStackSlug(String? streamUrl) {
  final value = streamUrl?.trim() ?? '';
  if (value.isEmpty) return null;
  final match = directStackSlugPattern.firstMatch(value);
  final slug = match?.group(1) ?? '';
  if (slug.isEmpty || slug == '.' || slug == '..') return null;
  return slug;
}

/// One member of a Free TV stack, as Moonbase lists it.
class StackMemberFeed {
  final String memberId;
  final String provider;
  final String name;
  final String playUrl;
  final bool isPrimary;

  const StackMemberFeed({
    required this.memberId,
    required this.provider,
    required this.name,
    required this.playUrl,
    required this.isPrimary,
  });

  StackMemberFeed copyWith({bool? isPrimary}) {
    return StackMemberFeed(
      memberId: memberId,
      provider: provider,
      name: name,
      playUrl: playUrl,
      isPrimary: isPrimary ?? this.isPrimary,
    );
  }
}

/// Label in the feed list. The primary row says so. A repeated provider keeps
/// the member name so two Pluto feeds are not the same line.
String stackFeedLabel(StackMemberFeed member) {
  final provider = member.provider.trim();
  final name = member.name.trim();
  final id = member.memberId.trim();
  final base = provider.isNotEmpty
      ? provider
      : (name.isEmpty || name == id ? 'Feed' : name);
  final distinct =
      provider.isNotEmpty &&
      name.isNotEmpty &&
      name != id &&
      name.toLowerCase() != provider.toLowerCase();
  final label = distinct ? '$base · $name' : base;
  return member.isPrimary ? '$label · primary' : label;
}

/// Provider only, for the short toast after a switch.
String stackProviderName(StackMemberFeed member) {
  final provider = member.provider.trim();
  if (provider.isNotEmpty) return provider;
  final name = member.name.trim();
  if (name.isNotEmpty && name != member.memberId) return name;
  return 'Feed';
}

StackMemberFeed? primaryStackMember(Iterable<StackMemberFeed> members) {
  StackMemberFeed? first;
  for (final member in members) {
    first ??= member;
    if (member.isPrimary) return member;
  }
  return first;
}

/// Moonbase `GET/PUT Moonfin/LiveTv/Direct/Stacks/{slug}/...`.
/// A bad body is an empty list, not a throw.
List<StackMemberFeed> parseStackFeeds(String body) {
  final dynamic decoded;
  try {
    decoded = jsonDecode(body);
  } on FormatException {
    return const [];
  }
  final dynamic raw = decoded is List
      ? decoded
      : decoded is Map
      ? (decoded['feeds'] ?? decoded['Feeds'])
      : null;
  if (raw is! List) return const [];
  final feeds = <StackMemberFeed>[];
  for (final item in raw) {
    if (item is! Map) continue;
    final memberId = _text(item['memberId'] ?? item['MemberId']);
    if (memberId.isEmpty) continue;
    feeds.add(
      StackMemberFeed(
        memberId: memberId,
        provider: _text(item['provider'] ?? item['Provider']),
        name: _text(item['name'] ?? item['Name']),
        playUrl: _text(item['playUrl'] ?? item['PlayUrl']),
        isPrimary: item['isPrimary'] == true || item['IsPrimary'] == true,
      ),
    );
  }
  return feeds;
}

/// Same stack playlist, with a query the player and any HLS cache have not seen.
String bustStackStreamUrl(String streamUrl, {required int nonce}) {
  if (nonce <= 0) return streamUrl;
  final uri = Uri.tryParse(streamUrl);
  if (uri == null || !uri.hasScheme) {
    final join = streamUrl.contains('?') ? '&' : '?';
    return '$streamUrl${join}mofin_primary=$nonce';
  }
  final params = Map<String, String>.from(uri.queryParameters);
  params['mofin_primary'] = '$nonce';
  return uri.replace(queryParameters: params).toString();
}

Uri stackFeedsUri(String? baseUrl, String slug) => _moonbase(
  baseUrl,
  'Moonfin/LiveTv/Direct/Stacks/${Uri.encodeComponent(slug)}/Feeds',
);

Uri stackPrimaryUri(String? baseUrl, String slug) => _moonbase(
  baseUrl,
  'Moonfin/LiveTv/Direct/Stacks/${Uri.encodeComponent(slug)}/Primary',
);

Uri _moonbase(String? baseUrl, String path) {
  final base = (baseUrl ?? '').trim().replaceAll(RegExp(r'/+$'), '');
  final root = base.endsWith('/') ? base : '$base/';
  return Uri.parse(root).resolve(path);
}

String _text(Object? value) => value?.toString().trim() ?? '';

/// Asks Moonbase for a stack's members and tells it which one plays first.
class StackFeedClient {
  StackFeedClient({
    required DirectIptvTransport transport,
    required this.baseUrl,
    required Map<String, String> headers,
  }) : _transport = transport,
       _headers = headers;

  final DirectIptvTransport _transport;
  final String baseUrl;
  final Map<String, String> _headers;

  Future<List<StackMemberFeed>?> feeds(String slug) async {
    try {
      final result = await _transport.send(
        'GET',
        stackFeedsUri(baseUrl, slug),
        {..._headers, 'Accept': 'application/json'},
        timeout: const Duration(seconds: 12),
      );
      if (result.statusCode < 200 || result.statusCode >= 300) return null;
      return parseStackFeeds(result.body);
    } catch (_) {
      return null;
    }
  }

  Future<bool> setPrimary(String slug, String memberId) async {
    try {
      final result = await _transport.send(
        'PUT',
        stackPrimaryUri(baseUrl, slug),
        {
          ..._headers,
          'Accept': 'application/json',
          'Content-Type': 'application/json',
        },
        body: jsonEncode({'memberId': memberId}),
        timeout: const Duration(seconds: 12),
      );
      return result.statusCode >= 200 && result.statusCode < 300;
    } catch (_) {
      return false;
    }
  }
}

/// What to do after the viewer picks a stack member.
class StackSwitchPlan {
  final bool saved;

  /// Cache-busted stack playlist. Null when [saved] is false: keep playing.
  final String? streamUrl;

  const StackSwitchPlan({required this.saved, this.streamUrl});
}

/// PUT the new primary, then reload the stack URL. A failed save does not
/// change the URL, so the stream that is already up stays up.
Future<StackSwitchPlan> commitStackPrimary({
  required StackFeedClient client,
  required String slug,
  required String memberId,
  required String stackUrl,
  required int nonce,
}) async {
  final saved = await client.setPrimary(slug, memberId);
  if (!saved) return const StackSwitchPlan(saved: false);
  return StackSwitchPlan(
    saved: true,
    streamUrl: bustStackStreamUrl(stackUrl, nonce: nonce),
  );
}

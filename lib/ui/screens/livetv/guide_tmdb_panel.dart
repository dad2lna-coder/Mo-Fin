import 'dart:async';

import 'package:flutter/widgets.dart';

import '../../../direct_iptv/guide_tmdb.dart';
import '../../../direct_iptv/guide_tmdb_client.dart';

/// Which picture to paint for the focused programme. A TMDB still or poster
/// wins, then the guide's own programme icon, then the channel logo.
/// Grid cells do not use this — one decoded image is enough for a 32-bit box.
class GuideFocusedArt {
  final String url;
  final bool wide;
  final bool logo;

  const GuideFocusedArt({
    required this.url,
    this.wide = true,
    this.logo = false,
  });
}

GuideFocusedArt? guideFocusedArt({
  GuideTmdbHit? hit,
  String? programImageUrl,
  String? channelLogoUrl,
}) {
  final still = hit?.stillUrl?.trim();
  if (still != null && still.isNotEmpty) {
    return GuideFocusedArt(url: still);
  }
  final poster = hit?.posterUrl?.trim();
  if (poster != null && poster.isNotEmpty) {
    return GuideFocusedArt(url: poster, wide: false);
  }
  final program = programImageUrl?.trim();
  if (program != null && program.isNotEmpty) {
    return GuideFocusedArt(url: program);
  }
  final logo = channelLogoUrl?.trim();
  if (logo != null && logo.isNotEmpty) {
    return GuideFocusedArt(url: logo, wide: false, logo: true);
  }
  return null;
}

/// One focused-programme image. Decode size is capped so the Fire TV does
/// not keep a full-resolution still next to the player.
class GuideProgramArt extends StatelessWidget {
  final String url;
  final double width;
  final double height;
  final BoxFit fit;
  final bool expand;
  final Widget? fallback;

  const GuideProgramArt({
    super.key,
    required this.url,
    required this.width,
    required this.height,
    this.fit = BoxFit.cover,
    this.expand = false,
    this.fallback,
  });

  @override
  Widget build(BuildContext context) {
    final image = Image.network(
      url,
      width: expand ? null : width,
      height: expand ? null : height,
      fit: fit,
      cacheWidth: _artPx(context, width),
      cacheHeight: _artPx(context, height),
      errorBuilder: (_, _, _) =>
          fallback ?? const SizedBox.shrink(),
    );
    if (!expand) return image;
    return SizedBox.expand(child: image);
  }
}

int _artPx(BuildContext context, double logical) {
  final px = (logical * MediaQuery.devicePixelRatioOf(context)).round();
  if (px < 1) return 1;
  if (px > 256) return 256;
  return px;
}

/// Debounces focus and paints TMDB facts when the match is confident.
///
/// [builder] is called with null while there is no key, no result yet, or
/// no confident match. Callers keep the EPG text in that case. The panel
/// is not focusable; the guide's D-pad order stays where it was.
///
/// [embedArt] paints [guideFocusedArt] above the text. Pass the programme
/// icon and the channel logo. Leave it off for the grid and for heroes
/// that already have their own plate.
class GuideTmdbBinder extends StatefulWidget {
  final GuideQuery? query;
  final String? programImageUrl;
  final String? channelLogoUrl;
  final bool embedArt;
  final Widget Function(BuildContext context, GuideTmdbHit? hit) builder;

  const GuideTmdbBinder({
    super.key,
    required this.query,
    required this.builder,
    this.programImageUrl,
    this.channelLogoUrl,
    this.embedArt = false,
  });

  @override
  State<GuideTmdbBinder> createState() => _GuideTmdbBinderState();
}

class _GuideTmdbBinderState extends State<GuideTmdbBinder> {
  static const _debounce = Duration(milliseconds: 600);

  Timer? _timer;
  int _token = 0;
  String _key = '';
  GuideTmdbHit? _hit;

  @override
  void initState() {
    super.initState();
    _arm();
  }

  @override
  void didUpdateWidget(covariant GuideTmdbBinder oldWidget) {
    super.didUpdateWidget(oldWidget);
    final next = widget.query;
    final previous = oldWidget.query;
    if (next == null && previous == null) return;
    if (next != null &&
        previous != null &&
        guideTmdbCacheKey(next) == guideTmdbCacheKey(previous) &&
        next.episodeTitle == previous.episodeTitle) {
      return;
    }
    _arm();
  }

  @override
  void dispose() {
    _timer?.cancel();
    _token++;
    super.dispose();
  }

  void _arm() {
    _timer?.cancel();
    final query = widget.query;
    final key = query == null ? '' : guideTmdbCacheKey(query);
    if (key != _key) {
      _key = key;
      _hit = query == null
          ? null
          : GuideTmdbLookup.shared.cachedHit(query);
    }
    if (query == null || key.isEmpty) return;
    final token = ++_token;
    unawaited(_schedule(query, key, token));
  }

  Future<void> _schedule(GuideQuery query, String key, int token) async {
    final apiKey = await GuideTmdbLookup.shared.peekKey();
    if (!mounted || token != _token) return;
    if (apiKey.isEmpty) return;
    _timer = Timer(_debounce, () async {
      final hit = await GuideTmdbLookup.shared.lookup(query);
      if (!mounted || token != _token || _key != key) return;
      if (hit == _hit) return;
      setState(() => _hit = hit);
    });
  }

  @override
  Widget build(BuildContext context) {
    final text = widget.builder(context, _hit);
    if (!widget.embedArt) {
      return ExcludeFocus(child: text);
    }
    final art = guideFocusedArt(
      hit: _hit,
      programImageUrl: widget.programImageUrl,
      channelLogoUrl: widget.channelLogoUrl,
    );
    return ExcludeFocus(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          if (art != null)
            Padding(
              padding: const EdgeInsets.only(bottom: 8),
              child: GuideProgramArt(
                url: art.url,
                width: art.wide ? 128 : 48,
                height: 72,
                fit: art.logo ? BoxFit.contain : BoxFit.cover,
              ),
            ),
          text,
        ],
      ),
    );
  }
}

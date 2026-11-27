import 'dart:convert';

import 'package:flutter/foundation.dart' show kIsWeb;

import 'guide_tmdb.dart';
import 'models.dart';
import 'mofin_report.dart';

/// Reads an M3U playlist. Attribute names are matched without case, and the
/// channel name is the text after the comma that is not inside quotes.
List<ParsedM3uChannel> parseM3u(String body) {
  final text = body.startsWith('\uFEFF') ? body.substring(1) : body;
  final lines = text.split(RegExp(r'\r\n|\n|\r'));
  final channels = <ParsedM3uChannel>[];
  Map<String, String>? attributes;
  String? name;
  final pendingSubtitles = <DirectSubtitle>[];

  void reset() {
    attributes = null;
    name = null;
    pendingSubtitles.clear();
  }

  for (final raw in lines) {
    final line = raw.trim();
    if (line.isEmpty) continue;
    if (line.startsWith('#EXTINF:')) {
      reset();
      final payload = line.substring('#EXTINF:'.length);
      final comma = _commaOutsideQuotes(payload);
      final header = comma < 0 ? payload : payload.substring(0, comma);
      name = comma < 0 ? '' : payload.substring(comma + 1).trim();
      attributes = _attributes(header);
      final parsedAttributes = attributes!;
      final titled = parsedAttributes['tvg-name'];
      if ((name == null || name!.isEmpty) && titled != null) name = titled;
      pendingSubtitles.addAll(_subtitlesFromAttributes(parsedAttributes));
      continue;
    }
    if (line.startsWith('#EXTVLCOPT:')) {
      final option = line.substring('#EXTVLCOPT:'.length);
      final separator = option.indexOf('=');
      if (separator > 0 &&
          option.substring(0, separator).trim().toLowerCase() == 'sub-file') {
        final url = option.substring(separator + 1).trim();
        if (url.isNotEmpty) {
          pendingSubtitles.add(
            DirectSubtitle(url: url, title: 'Captions', codec: codecForUrl(url)),
          );
        }
      }
      continue;
    }
    if (line.toUpperCase().startsWith('#EXTSUB:')) {
      final url = line.substring('#EXTSUB:'.length).trim();
      if (url.isNotEmpty) {
        pendingSubtitles.add(
          DirectSubtitle(url: url, title: 'Captions', codec: codecForUrl(url)),
        );
      }
      continue;
    }
    if (line.startsWith('#')) continue;
    final parsedAttributes = attributes;
    if (parsedAttributes == null) continue;
    channels.add(
      ParsedM3uChannel(
        name: (name == null || name!.isEmpty) ? line : name!,
        streamUrl: line,
        tvgId: _blankToNull(parsedAttributes['tvg-id']),
        tvgName: _blankToNull(parsedAttributes['tvg-name']),
        logoUrl: _blankToNull(parsedAttributes['tvg-logo']),
        number: _blankToNull(
          parsedAttributes['tvg-chno'] ?? parsedAttributes['tvg-ch'],
        ),
        group: _blankToNull(parsedAttributes['group-title']),
        subtitles: List<DirectSubtitle>.of(pendingSubtitles),
        resolution: normalizeTvgResolution(parsedAttributes['tvg-resolution']),
        mofinWorking: parseMofinWorking(parsedAttributes['x-mofin-working']),
        mofinChecked: normalizeMofinChecked(parsedAttributes['x-mofin-checked']),
        stackSize: parseMofinStack(parsedAttributes['x-mofin-stack']),
        stackMembers: parseMofinMembers(parsedAttributes['x-mofin-members']),
        mofinRecUrl: _blankToNull(parsedAttributes['x-mofin-rec-url']),
      ),
    );
    reset();
  }
  return channels;
}

class ParsedM3uChannel {
  final String name;
  final String streamUrl;
  final String? tvgId;
  final String? tvgName;
  final String? logoUrl;
  final String? number;
  final String? group;
  final List<DirectSubtitle> subtitles;
  final String? resolution;
  final bool? mofinWorking;
  final String? mofinChecked;
  final int? stackSize;
  final List<String> stackMembers;
  final String? mofinRecUrl;

  const ParsedM3uChannel({
    required this.name,
    required this.streamUrl,
    this.tvgId,
    this.tvgName,
    this.logoUrl,
    this.number,
    this.group,
    this.subtitles = const [],
    this.resolution,
    this.mofinWorking,
    this.mofinChecked,
    this.stackSize,
    this.stackMembers = const [],
    this.mofinRecUrl,
  });
}

/// XMLTV. Programmes are matched to channels by the `channel` attribute,
/// which Dispatcharr copies from `tvg-id`. [now] null keeps every programme.
/// A windowed read goes through [XmltvScan] so a large guide is not kept
/// as one string.
List<ParsedXmltvProgramme> parseXmltv(
  String body, {
  DateTime? now,
  bool lowRam = false,
}) {
  final scan = XmltvScan(now: now, lowRam: lowRam);
  const size = 4096;
  for (var i = 0; i < body.length; i += size) {
    final end = i + size < body.length ? i + size : body.length;
    scan.add(body.substring(i, end));
  }
  scan.close();
  return scan.programmes;
}

class ParsedXmltvProgramme {
  final String channelId;
  final String title;
  final DateTime start;
  final DateTime end;
  final String? overview;
  final String? episodeTitle;
  final int? seasonNumber;
  final int? episodeNumber;
  final List<String> categories;
  final int? year;
  final DateTime? originalAirDate;
  final String? imageUrl;
  final double? rating;
  final List<String> actors;

  const ParsedXmltvProgramme({
    required this.channelId,
    required this.title,
    required this.start,
    required this.end,
    this.overview,
    this.episodeTitle,
    this.seasonNumber,
    this.episodeNumber,
    this.categories = const [],
    this.year,
    this.originalAirDate,
    this.imageUrl,
    this.rating,
    this.actors = const [],
  });
}

class ParsedXmltvChannel {
  final String id;
  final String name;
  final String? iconUrl;

  const ParsedXmltvChannel({
    required this.id,
    required this.name,
    this.iconUrl,
  });
}

/// How far either side of "now" a streamed guide keeps. The full file is
/// never stored. Two hours back covers a show that started already, and
/// twelve hours forward covers the rest of the day. Grid cells stay text;
/// only the focused programme decodes an image, and each synopsis is cut
/// so the longer window still fits a 32-bit Fire TV.
const xmltvWindowPast = Duration(hours: 2);
const xmltvWindowFuture = Duration(hours: 12);

/// 1.5 GB and 2 GB devices keep six hours forward instead of twelve, and
/// at most this many programmes per channel. A 5-minute slot would
/// otherwise multiply the list until the box runs out of RAM.
const xmltvWindowFutureLowRam = Duration(hours: 6);
const xmltvLowRamProgrammeCap = 32;

Duration xmltvFutureWindow({required bool lowRam}) =>
    lowRam ? xmltvWindowFutureLowRam : xmltvWindowFuture;

const xmltvOverviewMax = 320;

/// Incremental XMLTV reader. Complete `<channel>` and `<programme>` elements
/// are taken as they arrive. One element is capped so a broken file cannot
/// grow without bound. [now] null keeps every programme; a value keeps those
/// that overlap the window around it.
class XmltvScan {
  XmltvScan({
    this.now,
    this.maxElementBytes = 2 * 1024 * 1024,
    bool lowRam = false,
  }) : past = xmltvWindowPast,
       future = xmltvFutureWindow(lowRam: lowRam),
       perChannelCap = lowRam ? xmltvLowRamProgrammeCap : null;

  final DateTime? now;
  final int maxElementBytes;
  final Duration past;
  final Duration future;
  final int? perChannelCap;
  final channels = <ParsedXmltvChannel>[];
  final programmes = <ParsedXmltvProgramme>[];

  final StringBuffer _pending = StringBuffer();
  final StringBuffer _skip = StringBuffer();
  bool _skipping = false;
  String _skipClose = '';
  bool _strippedBom = false;

  void add(String chunk) {
    var text = chunk;
    if (!_strippedBom) {
      _strippedBom = true;
      if (text.startsWith('\uFEFF')) text = text.substring(1);
    }
    if (_skipping) {
      _skip.write(text);
      final buffered = _skip.toString();
      final end = buffered.toLowerCase().indexOf(_skipClose);
      if (end < 0) {
        if (buffered.length > _skipClose.length) {
          _skip
            ..clear()
            ..write(buffered.substring(buffered.length - _skipClose.length + 1));
        }
        return;
      }
      _skipping = false;
      final rest = buffered.substring(end + _skipClose.length);
      _skip.clear();
      _pending.write(rest);
    } else {
      _pending.write(text);
    }
    _drain();
  }

  void close() {
    _pending.clear();
    _skip.clear();
    final cap = perChannelCap;
    if (cap == null || cap < 1 || programmes.length <= cap) return;
    final trimmed = capXmltvProgrammes(programmes, cap, now: now);
    if (trimmed.length == programmes.length) return;
    programmes
      ..clear()
      ..addAll(trimmed);
  }

  static final _elementOpen = RegExp(
    '<(?:channel|programme)',
    caseSensitive: false,
  );
  static final _channelClose = RegExp('</channel>', caseSensitive: false);
  static final _programmeClose = RegExp('</programme>', caseSensitive: false);

  /// Walks the buffer by offset. Lowercasing or copying the rest of the
  /// buffer for every element made a large chunk quadratic, which froze the
  /// web UI when the browser handed over the guide in a few big pieces.
  void _drain() {
    final text = _pending.toString();
    var pos = 0;
    while (true) {
      final open = _firstMatchFrom(_elementOpen, text, pos);
      if (open == null) {
        if (text.length - pos > 64) pos = text.length - 64;
        break;
      }
      final start = open.start;
      pos = start;
      final isChannel = open.group(0)!.length == '<channel'.length;
      final close = _firstMatchFrom(
        isChannel ? _channelClose : _programmeClose,
        text,
        start,
      );
      if (close == null) {
        if (text.length - start > maxElementBytes) {
          _skipping = true;
          _skipClose = isChannel ? '</channel>' : '</programme>';
          final tail = _skipClose.length - 1;
          _skip
            ..clear()
            ..write(text.substring(text.length - tail));
          pos = text.length;
        }
        break;
      }
      _consume(text.substring(start, close.end), isChannel);
      pos = close.end;
    }
    _pending
      ..clear()
      ..write(pos == 0 ? text : text.substring(pos));
  }

  static Match? _firstMatchFrom(RegExp pattern, String text, int start) {
    final matches = pattern.allMatches(text, start).iterator;
    return matches.moveNext() ? matches.current : null;
  }

  void _consume(String element, bool isChannel) {
    final openEnd = element.indexOf('>');
    if (openEnd < 0) return;
    final open = element.substring(0, openEnd);
    final close = isChannel ? '</channel>' : '</programme>';
    final inner = element.substring(openEnd + 1, element.length - close.length);
    final attrs = _attributes(open);
    if (isChannel) {
      final id = attrs['id'];
      if (id == null || id.isEmpty) return;
      final name = _firstTag(inner, 'display-name') ?? id;
      channels.add(
        ParsedXmltvChannel(id: id, name: name, iconUrl: _iconSrc(inner)),
      );
      return;
    }
    final channel = attrs['channel'];
    final start = parseXmltvTime(attrs['start']);
    final stop = parseXmltvTime(attrs['stop']);
    if (channel == null || channel.isEmpty || start == null || stop == null) {
      return;
    }
    if (!stop.isAfter(start)) return;
    if (!_inWindow(start, stop)) return;
    final title = _firstTag(inner, 'title') ?? '';
    if (title.isEmpty) return;
    final numbering = _episodeNumbering(inner);
    final dateText = _firstTag(inner, 'date');
    programmes.add(
      ParsedXmltvProgramme(
        channelId: channel,
        title: title,
        start: start,
        end: stop,
        overview: _capOverview(_firstTag(inner, 'desc')),
        episodeTitle: _firstTag(inner, 'sub-title'),
        seasonNumber: numbering?.season,
        episodeNumber: numbering?.episode,
        categories: _allTags(inner, 'category'),
        year: parseXmltvYear(dateText),
        originalAirDate: parseXmltvAirDate(dateText),
        imageUrl: _iconSrc(inner),
        rating: _starRating(inner),
        actors: _creditsActors(inner),
      ),
    );
  }

  bool _inWindow(DateTime start, DateTime end) {
    final moment = now;
    if (moment == null) return true;
    final from = moment.subtract(past);
    final to = moment.add(future);
    return end.isAfter(from) && start.isBefore(to);
  }
}

/// Keeps the programmes closest to [now] when one channel has more than
/// [cap] inside the window. A normal half-hour grid is under the cap.
List<ParsedXmltvProgramme> capXmltvProgrammes(
  List<ParsedXmltvProgramme> programmes,
  int cap, {
  DateTime? now,
}) {
  if (cap < 1) return programmes;
  final grouped = <String, List<ParsedXmltvProgramme>>{};
  for (final programme in programmes) {
    (grouped[programme.channelId] ??= []).add(programme);
  }
  var over = false;
  for (final list in grouped.values) {
    if (list.length > cap) {
      over = true;
      break;
    }
  }
  if (!over) return programmes;
  final kept = <ParsedXmltvProgramme>[];
  for (final list in grouped.values) {
    if (list.length <= cap) {
      kept.addAll(list);
      continue;
    }
    final ranked = List<ParsedXmltvProgramme>.of(list)
      ..sort((a, b) {
        final byDistance = _programmeDistance(a, now).compareTo(
          _programmeDistance(b, now),
        );
        if (byDistance != 0) return byDistance;
        return a.start.compareTo(b.start);
      });
    final chosen = ranked.take(cap).toList()
      ..sort((a, b) => a.start.compareTo(b.start));
    kept.addAll(chosen);
  }
  return kept;
}

int _programmeDistance(ParsedXmltvProgramme programme, DateTime? now) {
  final moment = now;
  if (moment == null) return 0;
  if (!moment.isBefore(programme.start) && moment.isBefore(programme.end)) {
    return 0;
  }
  if (!programme.end.isAfter(moment)) {
    return moment.difference(programme.end).inSeconds;
  }
  return programme.start.difference(moment).inSeconds;
}

/// Drops programmes outside the short low-RAM window and applies
/// [xmltvLowRamProgrammeCap], keeping the ones closest to [now]. Returns
/// [programs] unchanged when nothing was removed.
List<DirectProgram> trimGuidePrograms(
  List<DirectProgram> programs, {
  required DateTime now,
}) {
  final from = now.subtract(xmltvWindowPast);
  final to = now.add(xmltvWindowFutureLowRam);
  final grouped = <String, List<DirectProgram>>{};
  var outside = 0;
  for (final program in programs) {
    if (!program.end.isAfter(from) || !program.start.isBefore(to)) {
      outside++;
      continue;
    }
    (grouped[program.channelKey] ??= []).add(program);
  }
  var over = false;
  for (final list in grouped.values) {
    if (list.length > xmltvLowRamProgrammeCap) {
      over = true;
      break;
    }
  }
  if (outside == 0 && !over) return programs;
  final kept = <DirectProgram>[];
  for (final list in grouped.values) {
    if (list.length <= xmltvLowRamProgrammeCap) {
      kept.addAll(list);
      continue;
    }
    final ranked = List<DirectProgram>.of(list)
      ..sort((a, b) {
        final byDistance = _directDistance(a, now).compareTo(
          _directDistance(b, now),
        );
        if (byDistance != 0) return byDistance;
        return a.start.compareTo(b.start);
      });
    kept.addAll(ranked.take(xmltvLowRamProgrammeCap));
  }
  kept.sort((a, b) => a.start.compareTo(b.start));
  return kept;
}

int _directDistance(DirectProgram program, DateTime now) {
  if (!now.isBefore(program.start) && now.isBefore(program.end)) return 0;
  if (!program.end.isAfter(now)) return now.difference(program.end).inSeconds;
  return program.start.difference(now).inSeconds;
}

/// `https://jmp2.uk/plu-<id>.m3u8`. A channel id that already starts with
/// `plu-` is not prefixed twice. On web the same playlist comes from the
/// page's own server instead, see [plutoWebProxyUrl].
String plutoStreamUrl(String channelId) {
  var id = channelId.trim();
  if (id.toLowerCase().startsWith('plu-')) id = id.substring(4);
  if (id.isEmpty) id = channelId.trim();
  if (kIsWeb) return plutoWebProxyUrl(id);
  return 'https://jmp2.uk/plu-$id.m3u8';
}

/// `<page origin>/mofin/pluto/plu-<id>.m3u8`. jmp2.uk and Pluto's stitcher
/// send no CORS headers a browser accepts, so the web app's server proxies
/// the playlists, keys, segments and subtitles and rewrites every URI back
/// through itself. The origin comes from [page] (default [Uri.base]), so a
/// non-default port such as :8443 carries over.
String plutoWebProxyUrl(String id, {Uri? page}) {
  final origin = (page ?? Uri.base).origin;
  return '$origin/mofin/pluto/plu-${Uri.encodeComponent(id)}.m3u8';
}

/// XMLTV `<date>`. A bare year is the production year. `YYYYMMDD` is an
/// air date and still carries that year (epoch and zero dates do not).
int? parseXmltvYear(String? raw) {
  final text = raw?.trim() ?? '';
  if (text.isEmpty || _junkXmltvDate(text)) return null;
  final yearOnly = RegExp(r'^(\d{4})$').firstMatch(text);
  if (yearOnly != null) return _realGuideYear(int.parse(yearOnly.group(1)!));
  final compact = RegExp(r'^(\d{4})\d{4}$').firstMatch(text);
  if (compact != null) return _realGuideYear(int.parse(compact.group(1)!));
  final iso = RegExp(r'^(\d{4})-\d{2}-\d{2}').firstMatch(text);
  if (iso != null) return _realGuideYear(int.parse(iso.group(1)!));
  return null;
}

int? _realGuideYear(int year) {
  if (year < 1880 || year > 2100) return null;
  return year;
}

bool _junkXmltvDate(String text) {
  final compact = text.replaceAll(RegExp(r'[^0-9]'), '');
  return compact == '00010101' || compact == '19700101';
}

/// XMLTV `<date>` as a calendar day: `YYYYMMDD` or `YYYY-MM-DD`.
DateTime? parseXmltvAirDate(String? raw) {
  final text = raw?.trim() ?? '';
  if (text.isEmpty || _junkXmltvDate(text)) return null;
  final iso = RegExp(r'^(\d{4})-(\d{2})-(\d{2})').firstMatch(text);
  if (iso != null) {
    return _utcGuideDate(
      int.parse(iso.group(1)!),
      int.parse(iso.group(2)!),
      int.parse(iso.group(3)!),
    );
  }
  final compact = RegExp(r'^(\d{4})(\d{2})(\d{2})$').firstMatch(text);
  if (compact != null) {
    return _utcGuideDate(
      int.parse(compact.group(1)!),
      int.parse(compact.group(2)!),
      int.parse(compact.group(3)!),
    );
  }
  return null;
}

DateTime? _utcGuideDate(int year, int month, int day) {
  if (month < 1 || month > 12 || day < 1 || day > 31) return null;
  final date = DateTime.utc(year, month, day);
  if (date.year != year || date.month != month || date.day != day) return null;
  return date;
}

/// `20261021120000 +0000` and the same form with a colon in the offset.
DateTime? parseXmltvTime(String? raw) {
  if (raw == null) return null;
  final text = raw.trim();
  final match = RegExp(
    r'^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(?:\s*([+-])(\d{2}):?(\d{2}))?',
  ).firstMatch(text);
  if (match == null) return DateTime.tryParse(text)?.toLocal();
  final wall = DateTime.utc(
    int.parse(match.group(1)!),
    int.parse(match.group(2)!),
    int.parse(match.group(3)!),
    int.parse(match.group(4)!),
    int.parse(match.group(5)!),
    int.parse(match.group(6)!),
  );
  final sign = match.group(7);
  if (sign == null) return wall.toLocal();
  final offset = Duration(
    hours: int.parse(match.group(8)!),
    minutes: int.parse(match.group(9)!),
  );
  final instant = sign == '-' ? wall.add(offset) : wall.subtract(offset);
  return instant.toLocal();
}

/// Subtitle renditions declared on an HLS master. [master] must be the
/// playlist URL after redirects. Resolving `subtitle/en.m3u8` against the
/// pre-redirect `https://jmp2.uk/plu-<id>.m3u8` points at a 404.
List<DirectSubtitle> hlsSubtitleTracks(String playlist, Uri master) {
  final tracks = <DirectSubtitle>[];
  for (final raw in playlist.split(RegExp(r'\r\n|\n|\r'))) {
    final line = raw.trim();
    if (!line.toUpperCase().startsWith('#EXT-X-MEDIA:')) continue;
    final attrs = _attributes(line.substring('#EXT-X-MEDIA:'.length));
    if ((attrs['type'] ?? '').toUpperCase() != 'SUBTITLES') continue;
    final uri = attrs['uri'];
    if (uri == null || uri.isEmpty) continue;
    final absolute = master.resolve(uri).toString();
    final language = _blankToNull(attrs['language']);
    tracks.add(
      DirectSubtitle(
        url: absolute,
        title: _blankToNull(attrs['name']) ?? 'Captions',
        language: language,
        codec: codecForUrl(absolute),
      ),
    );
  }
  return tracks;
}

/// Joins a Dispatcharr base with a path, or returns [path] when it is already
/// absolute. An empty path means [base] itself is the document.
Uri resolveSourceUri(String base, String path) {
  final trimmedPath = path.trim();
  final trimmedBase = base.trim();
  if (trimmedPath.startsWith('http://') || trimmedPath.startsWith('https://')) {
    return Uri.parse(trimmedPath);
  }
  if (trimmedPath.isEmpty) return Uri.parse(trimmedBase);
  final root = trimmedBase.endsWith('/') ? trimmedBase : '$trimmedBase/';
  final relative = trimmedPath.startsWith('/')
      ? trimmedPath.substring(1)
      : trimmedPath;
  return Uri.parse(root).resolve(relative);
}

String codecForUrl(String url) {
  final path = Uri.tryParse(url)?.path.toLowerCase() ?? url.toLowerCase();
  if (path.endsWith('.ass') || path.endsWith('.ssa')) return 'ass';
  if (path.endsWith('.srt')) return 'srt';
  if (path.endsWith('.vtt') || path.endsWith('.webvtt')) return 'vtt';
  return 'vtt';
}

bool looksLikeHls(String url) {
  final path = Uri.tryParse(url)?.path.toLowerCase() ?? url.toLowerCase();
  return path.endsWith('.m3u8') || path.endsWith('.m3u');
}

/// Web playback cannot read response headers off a raw MPEG-TS stream, and
/// the Range probe then sits until it times out. HLS playlists answer
/// immediately, so only those are worth asking. Other platforms still probe.
bool shouldProbeMofinMember({required bool isWeb, required String streamUrl}) {
  if (!isWeb) return true;
  return looksLikeHls(streamUrl);
}

DirectIptvSnapshot assembleSnapshot({
  required DirectIptvSource source,
  required String m3u,
  required String? epg,
  List<ParsedXmltvProgramme>? programmes,
  List<ParsedXmltvChannel>? xmlChannels,
  required DateTime fetchedAt,
  DateTime? now,
  bool lowRam = false,
}) {
  final parsedProgrammes = programmes ??
      (epg == null || epg.trim().isEmpty
          ? const <ParsedXmltvProgramme>[]
          : parseXmltv(epg, now: now, lowRam: lowRam));
  if (source.kind == DirectIptvKind.pluto) {
    var guideChannels = xmlChannels;
    var guideProgrammes = parsedProgrammes;
    if ((guideChannels == null || guideChannels.isEmpty) &&
        epg != null &&
        epg.trim().isNotEmpty &&
        programmes == null) {
      final scan = XmltvScan(now: now, lowRam: lowRam);
      scan.add(epg);
      scan.close();
      guideChannels = scan.channels;
      guideProgrammes = scan.programmes;
    }
    return _snapshotFromXmlChannels(
      source: source,
      xmlChannels: guideChannels ?? const [],
      programmes: guideProgrammes,
      fetchedAt: fetchedAt,
    );
  }
  if (xmlChannels != null && xmlChannels.isNotEmpty && m3u.trim().isEmpty) {
    return _snapshotFromXmlChannels(
      source: source,
      xmlChannels: xmlChannels,
      programmes: parsedProgrammes,
      fetchedAt: fetchedAt,
    );
  }
  final parsed = parseM3u(m3u);
  final channels = <DirectChannel>[];
  final seen = <String>{};
  for (var i = 0; i < parsed.length; i++) {
    final entry = parsed[i];
    final tvgId = entry.tvgId;
    final baseId = 'direct:${source.id}:${tvgId ?? 'n$i'}';
    var id = baseId;
    var duplicate = 2;
    while (!seen.add(id)) {
      id = '$baseId~$duplicate';
      duplicate++;
    }
    channels.add(
      DirectChannel(
        id: id,
        sourceId: source.id,
        name: entry.name,
        streamUrl: _absoluteUrl(source, entry.streamUrl) ?? entry.streamUrl,
        number: entry.number,
        tvgId: tvgId,
        logoUrl: _absoluteUrl(source, entry.logoUrl),
        group: entry.group,
        subtitles: [
          for (final track in entry.subtitles)
            DirectSubtitle(
              url: _absoluteUrl(source, track.url) ?? track.url,
              title: track.title,
              language: track.language,
              codec: track.codec,
            ),
        ],
        resolution: entry.resolution,
        mofinWorking: entry.mofinWorking,
        mofinChecked: entry.mofinChecked,
        stackSize: entry.stackSize,
        stackMembers: entry.stackMembers,
        mofinRecUrl: _absoluteUrl(source, entry.mofinRecUrl),
      ),
    );
  }

  final byTvgId = <String, String>{};
  for (final channel in channels) {
    final tvgId = channel.tvgId;
    if (tvgId != null && tvgId.isNotEmpty && !byTvgId.containsKey(tvgId)) {
      byTvgId[tvgId] = channel.id;
    }
  }

  final programs = <DirectProgram>[];
  for (final programme in parsedProgrammes) {
    final channelId = byTvgId[programme.channelId];
    if (channelId == null) continue;
    programs.add(_programFromXml(programme, channelId));
  }

  return DirectIptvSnapshot(
    sourceId: source.id,
    fetchedAt: fetchedAt,
    channels: channels,
    programs: programs,
  );
}

DirectIptvSnapshot _snapshotFromXmlChannels({
  required DirectIptvSource source,
  required List<ParsedXmltvChannel> xmlChannels,
  required List<ParsedXmltvProgramme> programmes,
  required DateTime fetchedAt,
}) {
  final channels = <DirectChannel>[];
  final seen = <String>{};
  for (var i = 0; i < xmlChannels.length; i++) {
    final entry = xmlChannels[i];
    final baseId = 'direct:${source.id}:${entry.id}';
    var id = baseId;
    var duplicate = 2;
    while (!seen.add(id)) {
      id = '$baseId~$duplicate';
      duplicate++;
    }
    channels.add(
      DirectChannel(
        id: id,
        sourceId: source.id,
        name: entry.name,
        streamUrl: plutoStreamUrl(entry.id),
        tvgId: entry.id,
        logoUrl: _absoluteUrl(source, entry.iconUrl),
      ),
    );
  }
  final byTvgId = <String, String>{};
  for (final channel in channels) {
    final tvgId = channel.tvgId;
    if (tvgId != null && tvgId.isNotEmpty && !byTvgId.containsKey(tvgId)) {
      byTvgId[tvgId] = channel.id;
    }
  }
  final programs = <DirectProgram>[];
  for (final programme in programmes) {
    final channelId = byTvgId[programme.channelId];
    if (channelId == null) continue;
    programs.add(_programFromXml(programme, channelId));
  }
  return DirectIptvSnapshot(
    sourceId: source.id,
    fetchedAt: fetchedAt,
    channels: channels,
    programs: programs,
  );
}

/// Arguments are plain maps and strings so a caller can run this inside an
/// isolate. [now] is ISO-8601. When it is set, programmes outside the short
/// guide window are dropped before the snapshot is built. [lowRam] shortens
/// that window for a 2 GB device.
DirectIptvSnapshot assembleSnapshotIsolate(Map<String, dynamic> args) {
  final nowRaw = args['now'];
  return assembleSnapshot(
    source: DirectIptvSource.fromJson(
      Map<String, dynamic>.from(args['source'] as Map),
    ),
    m3u: args['m3u'] as String? ?? '',
    epg: args['epg'] as String?,
    fetchedAt: DateTime.parse(args['fetchedAt'] as String),
    now: nowRaw is String && nowRaw.isNotEmpty ? DateTime.parse(nowRaw) : null,
    lowRam: args['lowRam'] == true,
  );
}

String? _absoluteUrl(DirectIptvSource source, String? url) {
  final trimmed = url?.trim();
  if (trimmed == null || trimmed.isEmpty) return null;
  if (trimmed.startsWith('http://') || trimmed.startsWith('https://')) {
    return trimmed;
  }
  final base = source.baseUrl.trim();
  if (base.isEmpty) return trimmed;
  return resolveSourceUri(base, trimmed).toString();
}

Map<String, String> authHeaders(DirectIptvSource source) {
  // Browsers can't set User-Agent and treat it as a custom header that
  // forces a CORS preflight, which GitHub and many hosts reject.
  final headers = <String, String>{
    if (!kIsWeb) 'User-Agent': 'Moonfin',
    'Accept': '*/*',
  };
  final token = source.token.trim();
  if (token.isNotEmpty) {
    headers['Authorization'] = 'Bearer $token';
    return headers;
  }
  final username = source.username.trim();
  if (username.isNotEmpty) {
    final encoded = base64Encode(utf8.encode('$username:${source.password}'));
    headers['Authorization'] = 'Basic $encoded';
  }
  return headers;
}

/// Playback headers for [streamUri]. Authorization is kept only when that
/// host is [credentialHost] or a subdomain of it. A missing host drops the
/// credential rather than sending it to whoever answers the URL.
Map<String, String> headersForPlayback({
  required Map<String, String> headers,
  required Uri streamUri,
  String? credentialHost,
}) {
  final host = credentialHost?.trim() ?? '';
  if (host.isNotEmpty && _hostMatches(streamUri.host, host)) return headers;
  final copy = <String, String>{};
  headers.forEach((key, value) {
    if (key.toLowerCase() == 'authorization') return;
    copy[key] = value;
  });
  return copy;
}

bool _hostMatches(String host, String allowed) {
  final left = host.toLowerCase();
  final right = allowed.toLowerCase();
  if (left.isEmpty || right.isEmpty) return false;
  return left == right || left.endsWith('.$right');
}

List<DirectSubtitle> _subtitlesFromAttributes(Map<String, String> attributes) {
  const keys = ['tvg-cc-url', 'tvg-subtitle', 'subtitle-url', 'sub-url'];
  final tracks = <DirectSubtitle>[];
  for (final key in keys) {
    final url = attributes[key];
    if (url == null || url.isEmpty) continue;
    final language = _blankToNull(
      attributes['tvg-cc-lang'] ?? attributes['tvg-language'],
    );
    tracks.add(
      DirectSubtitle(
        url: url,
        title: 'Captions',
        language: language,
        codec: codecForUrl(url),
      ),
    );
  }
  return tracks;
}

int _commaOutsideQuotes(String value) {
  var quoted = false;
  for (var i = 0; i < value.length; i++) {
    final char = value[i];
    if (char == '"') quoted = !quoted;
    if (char == ',' && !quoted) return i;
  }
  return -1;
}

Map<String, String> _attributes(String header) {
  final result = <String, String>{};
  final pattern = RegExp(
    r'''([A-Za-z0-9_-]+)\s*=\s*(?:"([^"]*)"|([^",\s]+))''',
  );
  for (final match in pattern.allMatches(header)) {
    final raw = match.group(2) ?? match.group(3) ?? '';
    result[match.group(1)!.toLowerCase()] = _decodeXml(raw);
  }
  return result;
}

String? _iconSrc(String inner) {
  final match = RegExp(
    '<icon\\b([^>]*)/?>',
    caseSensitive: false,
  ).firstMatch(inner);
  if (match == null) return null;
  return _blankToNull(_attributes(match.group(1) ?? '')['src']);
}

SeasonEpisode? _episodeNumbering(String inner) {
  final matches = RegExp(
    '<episode-num\\b([^>]*)>(.*?)</episode-num>',
    caseSensitive: false,
    dotAll: true,
  ).allMatches(inner);
  SeasonEpisode? fallback;
  for (final match in matches) {
    final system = _attributes(match.group(1) ?? '')['system'];
    final value = _decodeXml(
      (match.group(2) ?? '').replaceAll(RegExp(r'<[^>]+>'), ''),
    ).trim();
    final parsed = parseEpisodeNum(value, system: system);
    if (parsed == null || !parsed.known) continue;
    if ((system ?? '').toLowerCase() == 'xmltv_ns') return parsed;
    fallback ??= parsed;
  }
  return fallback;
}

String? _elementBody(String inner, String tag) {
  final match = RegExp(
    '<$tag\\b[^>]*>(.*?)</$tag>',
    caseSensitive: false,
    dotAll: true,
  ).firstMatch(inner);
  return match?.group(1);
}

/// Actors inside `<credits>` only. A director, or an `<actor>` left outside
/// credits, is not a cast list. Four names is the plate cap.
List<String> _creditsActors(String inner) {
  final credits = _elementBody(inner, 'credits');
  if (credits == null) return const [];
  final names = _allTags(credits, 'actor');
  if (names.length <= 4) return names;
  return names.sublist(0, 4);
}

double? _starRating(String inner) {
  final block = _elementBody(inner, 'star-rating');
  if (block == null) return null;
  return parseXmltvStarRating(_firstTag(block, 'value'));
}

/// `8.2/10` or a bare 0–10 number. Content ratings and other scales are not
/// star ratings, and a zero is a missing score.
double? parseXmltvStarRating(String? text) {
  if (text == null) return null;
  final trimmed = text.trim();
  if (trimmed.isEmpty) return null;
  final slash = RegExp(
    r'^(\d+(?:\.\d+)?)\s*/\s*10(?:\.0+)?$',
  ).firstMatch(trimmed);
  final double? score;
  if (slash != null) {
    score = double.tryParse(slash.group(1)!);
  } else if (trimmed.contains('/')) {
    return null;
  } else {
    score = double.tryParse(trimmed);
  }
  if (score == null || score <= 0 || score > 10) return null;
  return score;
}

DirectProgram _programFromXml(
  ParsedXmltvProgramme programme,
  String channelId,
) {
  return DirectProgram(
    id: '$channelId|${programme.start.toUtc().toIso8601String()}',
    channelKey: channelId,
    title: programme.title,
    start: programme.start,
    end: programme.end,
    overview: programme.overview,
    episodeTitle: programme.episodeTitle,
    seasonNumber: programme.seasonNumber,
    episodeNumber: programme.episodeNumber,
    categories: programme.categories,
    year: programme.year,
    originalAirDate: programme.originalAirDate,
    imageUrl: programme.imageUrl,
    rating: programme.rating,
    actors: programme.actors,
  );
}

String? _firstTag(String inner, String tag) {
  final match = RegExp(
    '<$tag\\b[^>]*>(.*?)</$tag>',
    caseSensitive: false,
    dotAll: true,
  ).firstMatch(inner);
  final text = match?.group(1);
  if (text == null) return null;
  final decoded = _decodeXml(text.replaceAll(RegExp(r'<[^>]+>'), '')).trim();
  return decoded.isEmpty ? null : decoded;
}

List<String> _allTags(String inner, String tag) {
  return RegExp(
    '<$tag\\b[^>]*>(.*?)</$tag>',
    caseSensitive: false,
    dotAll: true,
  ).allMatches(inner).map((match) {
    return _decodeXml(
      (match.group(1) ?? '').replaceAll(RegExp(r'<[^>]+>'), ''),
    ).trim();
  }).where((text) => text.isNotEmpty).toList();
}

String _decodeXml(String value) {
  final amp = '&' 'amp;';
  final lt = '&' 'lt;';
  final gt = '&' 'gt;';
  final quot = '&' 'quot;';
  final apos = '&' 'apos;';
  final num = '&' '#39;';
  return value
      .replaceAll(amp, '&')
      .replaceAll(lt, '<')
      .replaceAll(gt, '>')
      .replaceAll(quot, '"')
      .replaceAll(apos, "'")
      .replaceAll(num, "'");
}

String? _blankToNull(String? value) {
  if (value == null) return null;
  final trimmed = value.trim();
  return trimmed.isEmpty ? null : trimmed;
}

String? _capOverview(String? text) {
  if (text == null || text.length <= xmltvOverviewMax) return text;
  var cut = text.substring(0, xmltvOverviewMax);
  final space = cut.lastIndexOf(' ');
  if (space >= xmltvOverviewMax - 80) cut = cut.substring(0, space);
  return '${cut.trimRight()}\u2026';
}

import 'dart:async';

import 'package:flutter/widgets.dart';
import 'package:get_it/get_it.dart';
import 'package:media_kit/media_kit.dart';
import 'package:media_kit_video/media_kit_video.dart';
import 'package:playback_core/playback_core.dart';

import '../../../playback/media_kit_player_backend.dart';
import '../../../util/platform_detection.dart';
import 'guide_preview_handoff.dart';

/// Small muted picture for the guide.
///
/// One [Player] for the whole guide session. Focus changes call [Player.open]
/// on that player. It is not disposed per focus: disposing while mpv is still
/// starting is what SIGSEGVs in `mpv_set_property` on Fire TV (null handle).
/// The player is disposed only when the guide is left or full-screen playback
/// is about to open, and that dispose is awaited.
///
/// Phones, desktop, and Fire TV all draw through media_kit's texture.
/// The native SurfaceView used for full-screen TV playback sits in its own
/// window and stays blank inside this clip. Captions are left off here
/// (`sid=no`); the player turns them back on when it opens the channel.
class DirectIptvPreviewPlayer extends StatefulWidget {
  final String? streamUrl;
  final Map<String, String> headers;

  const DirectIptvPreviewPlayer({
    super.key,
    required this.streamUrl,
    this.headers = const {},
  });

  /// Completes once the session player has been stopped and disposed.
  static Future<void> releaseActive() =>
      _DirectIptvPreviewPlayerState.releaseActive();

  @override
  State<DirectIptvPreviewPlayer> createState() =>
      _DirectIptvPreviewPlayerState();
}

class _GuidePreviewSession {
  Player? player;
  VideoController? controller;
  MediaKitPlayerBackend? borrowed;
  double? savedVolume;
  bool initializing = false;
  bool ready = false;
  String? opened;
  Future<void> tail = Future<void>.value();
  void Function()? stopWatching;
}

class _DirectIptvPreviewPlayerState extends State<DirectIptvPreviewPlayer>
    with WidgetsBindingObserver {
  static final _GuidePreviewSession _session = _GuidePreviewSession();
  static _DirectIptvPreviewPlayerState? _owner;

  static Future<void> releaseActive() {
    debugPrint('direct-iptv-preview: release');
    final pending = _enqueue(_disposeSession);
    GuidePreviewHandoff.hold(pending);
    return pending;
  }

  static Future<void> _enqueue(Future<void> Function() action) {
    final done = _session.tail.then((_) async {
      try {
        await action();
      } catch (error, stack) {
        debugPrint('direct-iptv-preview: $error\n$stack');
      }
    });
    _session.tail = done;
    return done;
  }

  int _want = 0;
  bool _failed = false;
  bool _held = false;
  bool _retired = false;
  Player? _watched;

  /// Idle mpv backend, so OK can keep that stream. Android TV's backend has
  /// no texture (it renders on a SurfaceView), and a busy player is left
  /// alone.
  MediaKitPlayerBackend? get _idleShared {
    if (PlatformDetection.useNativeVideoSurface) return null;
    if (!GetIt.instance.isRegistered<MediaKitPlayerBackend>()) return null;
    if (!GetIt.instance.isRegistered<PlayerBackend>()) return null;
    final backend = GetIt.instance<MediaKitPlayerBackend>();
    if (!identical(GetIt.instance<PlayerBackend>(), backend)) return null;
    if (backend.videoController == null) return null;
    if (GetIt.instance.isRegistered<PlaybackManager>() &&
        GetIt.instance<PlaybackManager>().state.isPlaying) {
      return null;
    }
    return backend;
  }

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    final previous = _owner;
    _owner = this;
    if (previous != null && !identical(previous, this)) {
      previous._retired = true;
      previous._want++;
    }
    _requestSync();
  }

  @override
  void didUpdateWidget(covariant DirectIptvPreviewPlayer oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.streamUrl != widget.streamUrl ||
        !_sameHeaders(oldWidget.headers, widget.headers)) {
      _requestSync();
    }
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.paused ||
        state == AppLifecycleState.hidden ||
        state == AppLifecycleState.detached) {
      _held = true;
      _requestSync();
      return;
    }
    if (state == AppLifecycleState.resumed && _held && !_retired) {
      _held = false;
      _session.opened = null;
      _requestSync();
    }
  }

  void _requestSync() {
    final want = ++_want;
    unawaited(_enqueue(() => _apply(want)));
  }

  void _notify() {
    if (!mounted || _retired) return;
    setState(() {});
  }

  bool _sameHeaders(Map<String, String> a, Map<String, String> b) {
    if (a.length != b.length) return false;
    for (final entry in a.entries) {
      if (b[entry.key] != entry.value) return false;
    }
    return true;
  }

  String _hostOf(String url) {
    final host = Uri.tryParse(url)?.host ?? '';
    return host.isEmpty ? 'stream' : host;
  }

  /// True only when [player] has a live mpv handle and this call is still
  /// the one the guide is waiting on. Nothing may call setProperty or
  /// setVolume until this returns.
  Future<bool> _usable(int want, Player player) async {
    if (_retired || want != _want) return false;
    final current = _session.borrowed?.player ?? _session.player;
    if (!identical(current, player)) return false;
    final dynamic native = player.platform;
    if (native == null) return false;
    try {
      if (native.disposed == true) return false;
      final handle = await native.handle;
      if (_retired || want != _want || native.disposed == true) return false;
      if (handle == null || handle == 0) {
        debugPrint('direct-iptv-preview: null handle');
        return false;
      }
      return true;
    } catch (error) {
      debugPrint('direct-iptv-preview: init failed $error');
      return false;
    }
  }

  /// VideoController calls mpv with `waitForInitialization: false` once it
  /// has the handle. Wait until that work has finished so a later dispose
  /// cannot free the handle underneath it.
  Future<void> _waitForVideo(dynamic native) async {
    try {
      final attached = native.waitForVideoControllerInitializationIfAttached();
      if (attached is Future) await attached;
    } catch (_) {}
    try {
      final completer = native.videoControllerCompleter;
      if (completer is Completer && !completer.isCompleted) {
        await completer.future.timeout(
          const Duration(seconds: 2),
          onTimeout: () {},
        );
      }
    } catch (_) {}
  }

  Future<void> _setProperty(
    int want,
    Player player,
    String key,
    String value,
  ) async {
    if (!await _usable(want, player)) {
      debugPrint('direct-iptv-preview: skip $key');
      return;
    }
    final dynamic native = player.platform;
    try {
      await native.setProperty(key, value, waitForInitialization: true);
    } catch (error) {
      debugPrint('direct-iptv-preview: setProperty $key failed $error');
    }
  }

  Future<void> _setVolume(int want, Player player, double volume) async {
    if (!await _usable(want, player)) {
      debugPrint('direct-iptv-preview: skip volume');
      return;
    }
    try {
      await player.setVolume(volume);
    } catch (error) {
      debugPrint('direct-iptv-preview: setVolume failed $error');
    }
  }

  Future<void> _ensurePlayer(int want) async {
    if (want != _want || _retired) return;
    final existing = _session.borrowed?.player ?? _session.player;
    if (existing != null) {
      if (!_session.ready) {
        final ready = await _usable(want, existing);
        if (ready &&
            identical(
              _session.borrowed?.player ?? _session.player,
              existing,
            )) {
          if (_session.borrowed == null) await _waitForVideo(existing.platform);
          if (await _usable(want, existing)) _session.ready = true;
        }
      }
      return;
    }
    final shared = _idleShared;
    if (shared != null) {
      _session.borrowed = shared;
      _session.controller = shared.videoController;
      _session.savedVolume = shared.player.state.volume;
      _session.ready = true;
      debugPrint('direct-iptv-preview: borrow');
      _notify();
      return;
    }
    debugPrint('direct-iptv-preview: create');
    MediaKit.ensureInitialized();
    final player = Player(
      configuration: const PlayerConfiguration(libass: false),
    );
    _session.player = player;
    _session.initializing = true;
    _session.controller = VideoController(
      player,
      configuration: VideoControllerConfiguration(hwdec: _hwdec),
    );
    _notify();
    final ready = await _usable(want, player);
    if (!identical(_session.player, player)) return;
    _session.initializing = false;
    if (!ready) {
      debugPrint('direct-iptv-preview: create aborted');
      return;
    }
    await _waitForVideo(player.platform);
    if (!await _usable(want, player)) return;
    _session.ready = true;
    await _setVolume(want, player, 0);
    await _setProperty(want, player, 'mute', 'yes');
    await _setProperty(want, player, 'sid', 'no');
    try {
      if (await _usable(want, player)) {
        await player.setPlaylistMode(PlaylistMode.none);
      }
    } catch (error) {
      debugPrint('direct-iptv-preview: playlist mode failed $error');
    }
    debugPrint('direct-iptv-preview: create ready');
  }

  String? get _hwdec {
    if (PlatformDetection.isAndroid && PlatformDetection.isTV) {
      // auto-copy puts frames in the Flutter texture. Plain `auto` can
      // decode onto a SurfaceView the guide never shows.
      return 'auto-copy';
    }
    if (PlatformDetection.isLinux) return 'auto-safe';
    return null;
  }

  Future<void> _apply(int want) async {
    if (want != _want || _retired || !mounted) return;
    final url = widget.streamUrl;
    if (_held || url == null || url.isEmpty) {
      await _stop(want);
      return;
    }
    final signature = '$url\n${widget.headers}';
    if (_session.opened == signature && !_failed) return;
    _failed = false;
    await _open(want, url, widget.headers, signature);
  }

  Future<void> _open(
    int want,
    String url,
    Map<String, String> headers,
    String signature,
  ) async {
    await _ensurePlayer(want);
    final player = _session.borrowed?.player ?? _session.player;
    if (player == null || !await _usable(want, player)) return;
    _watch(player);
    await _setVolume(want, player, 0);
    await _setProperty(want, player, 'mute', 'yes');
    await _setProperty(want, player, 'sid', 'no');
    if (!await _usable(want, player)) return;
    debugPrint('direct-iptv-preview: open ${_hostOf(url)}');
    try {
      await player.open(
        headers.isEmpty ? Media(url) : Media(url, httpHeaders: headers),
      );
    } catch (error) {
      debugPrint('direct-iptv-preview: open failed $error');
      if (want == _want && mounted && !_retired) {
        _failed = true;
        _notify();
      }
      return;
    }
    if (!await _usable(want, player)) return;
    _session.opened = signature;
    _failed = false;
    await _setProperty(want, player, 'mute', 'yes');
    await _setProperty(want, player, 'sid', 'no');
    _notify();
  }

  Future<void> _stop(int want) async {
    final player = _session.borrowed?.player ?? _session.player;
    if (player == null) return;
    if (_session.opened == null && !_session.ready && !_session.initializing) {
      return;
    }
    if (!await _usable(want, player)) return;
    debugPrint('direct-iptv-preview: stop');
    try {
      await player.stop();
    } catch (error) {
      debugPrint('direct-iptv-preview: stop failed $error');
    }
    if (identical(_session.borrowed?.player ?? _session.player, player)) {
      _session.opened = null;
    }
    _notify();
  }

  void _watch(Player player) {
    if (identical(_watched, player)) return;
    _session.stopWatching?.call();
    _watched = player;
    final sub = player.stream.error.listen((message) {
      if (_retired || message.trim().isEmpty) return;
      debugPrint('direct-iptv-preview: error');
      final want = ++_want;
      unawaited(
        _enqueue(() async {
          await _stop(want);
          _failed = true;
          _notify();
        }),
      );
    });
    _session.stopWatching = () {
      unawaited(sub.cancel());
    };
  }

  static Future<void> _releaseBorrowed(
    MediaKitPlayerBackend backend,
    double? volume,
  ) async {
    final player = backend.player;
    final dynamic native = player.platform;
    try {
      if (native != null && native.disposed != true) {
        await native.handle;
        if (native.disposed != true) {
          await native.setProperty('mute', 'no', waitForInitialization: true);
          await native.setProperty('sid', 'auto', waitForInitialization: true);
        }
      }
    } catch (error) {
      debugPrint('direct-iptv-preview: unmute failed $error');
    }
    try {
      await player.setVolume(volume ?? 100);
    } catch (_) {}
    try {
      await player.stop();
    } catch (_) {}
  }

  static Future<void> _disposeSession() async {
    final owner = _owner;
    owner?._want++;
    final player = _session.player;
    final borrowed = _session.borrowed;
    final ready = _session.ready;
    final url = _session.opened?.split('\n').first;
    final volume = _session.savedVolume;
    _session.stopWatching?.call();
    _session.stopWatching = null;
    _session.player = null;
    _session.controller = null;
    _session.borrowed = null;
    _session.ready = false;
    _session.initializing = false;
    _session.opened = null;
    owner?._watched = null;
    owner?._notify();
    try {
      await WidgetsBinding.instance.endOfFrame;
    } catch (_) {}

    if (borrowed != null &&
        ready &&
        url != null &&
        GuidePreviewHandoff.armedFor(url)) {
      debugPrint('direct-iptv-preview: handoff');
      GuidePreviewHandoff.present(
        borrowed.player,
        url,
        volume: volume ?? 100,
      );
      return;
    }
    if (player == null && borrowed == null) {
      if (!GuidePreviewHandoff.hasPending) GuidePreviewHandoff.disarm();
      debugPrint('direct-iptv-preview: dispose skipped');
      return;
    }
    GuidePreviewHandoff.disarm();
    if (borrowed != null) {
      debugPrint('direct-iptv-preview: release borrowed');
      await _releaseBorrowed(borrowed, volume);
      debugPrint('direct-iptv-preview: dispose done');
      return;
    }
    debugPrint('direct-iptv-preview: dispose begin');
    try {
      await player!.dispose();
      debugPrint('direct-iptv-preview: dispose done');
    } catch (error) {
      debugPrint('direct-iptv-preview: dispose failed $error');
    }
  }

  @override
  void dispose() {
    _retired = true;
    _want++;
    WidgetsBinding.instance.removeObserver(this);
    if (identical(_owner, this)) _owner = null;
    unawaited(DirectIptvPreviewPlayer.releaseActive());
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final controller = _session.controller;
    final show =
        controller != null &&
        !_failed &&
        !_held &&
        _session.opened != null &&
        identical(_owner, this);
    if (!show) return const SizedBox.shrink();
    return Video(
      controller: controller,
      controls: NoVideoControls,
      fit: BoxFit.cover,
      fill: const Color(0xFF000000),
      pauseUponEnteringBackgroundMode: true,
    );
  }
}

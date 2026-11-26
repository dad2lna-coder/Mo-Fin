import 'package:media_kit/media_kit.dart';

/// Lets full-screen playback keep a guide preview that is already on the
/// same media_kit player, instead of opening the stream a second time.
///
/// The preview arms this just before it leaves the tree. Dispose presents
/// the player only when that player is the shared backend and the open has
/// finished. A private preview player is disposed instead, and [released]
/// does not complete until that dispose has returned. Full-screen playback
/// waits on it so it never calls into mpv while the preview handle is going
/// away.
class GuidePreviewHandoff {
  static String? _armedUrl;
  static Player? _player;
  static String? _url;
  static double? _volume;
  static double? _restoredVolume;
  static Future<void> _released = Future<void>.value();

  /// Completes after the guide preview player has finished disposing.
  static Future<void> get released => _released;

  /// Chains [pending] onto [released]. Failures still unblock playback.
  static void hold(Future<void> pending) {
    _released = _released.then((_) => pending, onError: (_, _) {});
  }

  static bool get hasPending => _player != null;

  static void arm(String url) {
    _armedUrl = url;
    _player = null;
    _url = null;
    _volume = null;
    _restoredVolume = null;
  }

  static void disarm() {
    _armedUrl = null;
    _player = null;
    _url = null;
    _volume = null;
    _restoredVolume = null;
  }

  static bool armedFor(String? url) =>
      url != null && url.isNotEmpty && _armedUrl == url;

  /// [volume] is what the shared player used before the preview muted it.
  /// A player whose native handle is already gone is not presented.
  static void present(Player player, String url, {double? volume}) {
    if (!armedFor(url)) return;
    try {
      final dynamic native = player.platform;
      if (native == null || native.disposed == true) {
        disarm();
        return;
      }
    } catch (_) {
      disarm();
      return;
    }
    _player = player;
    _url = url;
    _volume = volume;
    _armedUrl = null;
  }

  /// True when [player] is already playing [url]. The arm is consumed
  /// either way so a later playback cannot skip its own open.
  static bool consume(Player player, String url) {
    final offered = _player;
    final offeredUrl = _url;
    final volume = _volume;
    _player = null;
    _url = null;
    _armedUrl = null;
    _volume = null;
    final samePlayer = offered != null && identical(offered, player);
    _restoredVolume = samePlayer ? volume : null;
    if (!samePlayer || offeredUrl == null) return false;
    return offeredUrl == url;
  }

  /// Volume to put back on the player [consume] just matched. Null when
  /// the preview was a private player and never changed this one.
  static double? takeRestoredVolume() {
    final volume = _restoredVolume;
    _restoredVolume = null;
    return volume;
  }
}

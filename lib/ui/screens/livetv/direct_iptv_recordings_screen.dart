import 'dart:async';

import 'package:flutter/material.dart';
import 'package:go_router/go_router.dart';

import '../../../direct_iptv/direct_iptv_recordings.dart';
import '../../navigation/destinations.dart';
import '../../widgets/focus/dpad_focus_marker.dart';
import '../../widgets/focus/request_initial_focus.dart';
import 'direct_guide_layout.dart';

/// Server recordings for the signed-in account. Delete calls Moonbase.
class DirectIptvRecordingsScreen extends StatefulWidget {
  final DirectIptvRecordings recordings;
  final ValueChanged<List<DirectRecording>>? onChanged;

  const DirectIptvRecordingsScreen({
    super.key,
    required this.recordings,
    this.onChanged,
  });

  @override
  State<DirectIptvRecordingsScreen> createState() =>
      _DirectIptvRecordingsScreenState();
}

class _DirectIptvRecordingsScreenState
    extends State<DirectIptvRecordingsScreen> {
  List<DirectRecording>? _items;
  String? _error;
  final Set<String> _deleting = {};
  Timer? _libraryPoll;
  bool _loadInFlight = false;

  @override
  void initState() {
    super.initState();
    unawaited(_load());
  }

  @override
  void dispose() {
    _libraryPoll?.cancel();
    super.dispose();
  }

  Future<void> _load({bool announceErrors = true}) async {
    if (_loadInFlight) return;
    _loadInFlight = true;
    try {
      final items = await widget.recordings.list();
      if (!mounted) return;
      setState(() {
        _items = _sorted(items);
        _error = null;
      });
      widget.onChanged?.call(_items!);
      _syncLibraryPoll();
    } on DirectIptvRecordingsException catch (error) {
      if (!mounted) return;
      if (_items == null) {
        setState(() {
          _items = const [];
          _error = error.message;
        });
      }
      if (announceErrors) _snack(error.message);
    } finally {
      _loadInFlight = false;
    }
  }

  void _syncLibraryPoll() {
    final waiting = _waitingOnLibrary(_items);
    if (!waiting) {
      _libraryPoll?.cancel();
      _libraryPoll = null;
      return;
    }
    _libraryPoll ??= Timer.periodic(const Duration(seconds: 15), (_) {
      if (!mounted) return;
      unawaited(_load(announceErrors: false));
    });
  }

  Future<void> _delete(DirectRecording item) async {
    if (_deleting.contains(item.id)) return;
    setState(() => _deleting.add(item.id));
    try {
      await widget.recordings.cancel(item.id);
      if (!mounted) return;
      setState(() {
        _items = [
          for (final recording in _items ?? const <DirectRecording>[])
            if (recording.id != item.id) recording,
        ];
        _deleting.remove(item.id);
      });
      widget.onChanged?.call(_items!);
      _syncLibraryPoll();
      _snack('Recording cancelled');
    } on DirectIptvRecordingsException catch (error) {
      if (!mounted) return;
      setState(() => _deleting.remove(item.id));
      _snack(error.message);
    }
  }

  void _openItem(DirectRecording item) {
    if (!_canPlay(item)) return;
    context.push(Destinations.item(item.itemId!.trim()));
  }

  void _snack(String message) {
    ScaffoldMessenger.of(context)
        .showSnackBar(SnackBar(content: Text(message)));
  }

  List<DirectRecording> _sorted(List<DirectRecording> items) {
    final copy = List<DirectRecording>.of(items);
    copy.sort((a, b) {
      final rank = _statusRank(a.status).compareTo(_statusRank(b.status));
      if (rank != 0) return rank;
      return a.start.compareTo(b.start);
    });
    return copy;
  }

  @override
  Widget build(BuildContext context) {
    final items = _items;
    return RequestInitialFocus(
      child: Scaffold(
        backgroundColor: const Color(0xFF071422),
        appBar: AppBar(
          backgroundColor: const Color(0xFF0C1A2E),
          foregroundColor: Colors.white,
          title: const Text('Recordings'),
        ),
        body: items == null
            ? const Center(child: CircularProgressIndicator())
            : items.isEmpty
            ? Center(
                child: Padding(
                  padding: const EdgeInsets.all(24),
                  child: Text(
                    _error ?? 'No recordings',
                    textAlign: TextAlign.center,
                    style: const TextStyle(color: Colors.white70),
                  ),
                ),
              )
            : ListView.separated(
                itemCount: items.length,
                separatorBuilder: (_, _) =>
                    const Divider(height: 1, color: Color(0xFF1E3A5F)),
                itemBuilder: (context, index) {
                  final item = items[index];
                  return _RecordingTile(
                    item: item,
                    autofocus: index == 0,
                    deleting: _deleting.contains(item.id),
                    onOpen: () => _openItem(item),
                    onDelete: () => unawaited(_delete(item)),
                  );
                },
              ),
      ),
    );
  }
}

bool _waitingOnLibrary(List<DirectRecording>? items) {
  if (items == null) return false;
  for (final item in items) {
    if (item.status == 'completed' && !_hasItem(item)) return true;
  }
  return false;
}

bool _canPlay(DirectRecording item) =>
    item.status == 'completed' && _hasItem(item);

bool _hasItem(DirectRecording item) =>
    (item.itemId?.trim().isNotEmpty ?? false);

int _statusRank(String status) {
  if (status == 'recording') return 0;
  if (status == 'scheduled') return 1;
  return 2;
}

class _RecordingTile extends StatelessWidget {
  final DirectRecording item;
  final bool autofocus;
  final bool deleting;
  final VoidCallback onOpen;
  final VoidCallback onDelete;

  const _RecordingTile({
    required this.item,
    required this.autofocus,
    required this.deleting,
    required this.onOpen,
    required this.onDelete,
  });

  @override
  Widget build(BuildContext context) {
    final canPlay = _canPlay(item);
    final start = item.start.toLocal();
    final status = directRecordingStatusLabel(item.status);
    final reason = item.failureReason?.trim() ?? '';
    final adding = item.status == 'completed' && !canPlay;
    final String statusLine;
    if (item.status == 'failed' && reason.isNotEmpty) {
      statusLine = '$status · $reason';
    } else if (adding) {
      statusLine = '$status · Adding to library…';
    } else {
      statusLine = status;
    }
    final details = Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(
          item.title.isEmpty ? item.tvgId : item.title,
          maxLines: 1,
          overflow: TextOverflow.ellipsis,
          style: const TextStyle(
            color: Colors.white,
            fontSize: 16,
            fontWeight: FontWeight.w600,
          ),
        ),
        const SizedBox(height: 2),
        Text(
          statusLine,
          maxLines: 2,
          overflow: TextOverflow.ellipsis,
          style: TextStyle(
            color: _statusColor(item.status),
            fontWeight: FontWeight.w600,
          ),
        ),
        Text(
          '${formatGuideDate(start)} · '
          '${formatGuideTime(start)} – ${formatGuideTime(item.end.toLocal())}',
          maxLines: 1,
          overflow: TextOverflow.ellipsis,
          style: const TextStyle(color: Colors.white60),
        ),
      ],
    );
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
      child: Row(
        children: [
          Padding(
            padding: const EdgeInsets.only(left: 8),
            child: Icon(
              Icons.fiber_manual_record,
              color: item.marksGuide ? const Color(0xFFEF4444) : Colors.white38,
              size: 16,
            ),
          ),
          Expanded(
            child: DpadFocusMarker(
              child: TextButton(
                autofocus: autofocus,
                onPressed: () {
                  if (canPlay) onOpen();
                },
                style: TextButton.styleFrom(
                  foregroundColor: Colors.white,
                  alignment: Alignment.centerLeft,
                  minimumSize: const Size(double.infinity, 48),
                  padding: const EdgeInsets.symmetric(
                    horizontal: 12,
                    vertical: 10,
                  ),
                ),
                child: details,
              ),
            ),
          ),
          if (canPlay)
            DpadFocusMarker(
              child: IconButton(
                tooltip: 'Play',
                onPressed: deleting ? null : onOpen,
                icon: const Icon(Icons.play_arrow, color: Colors.white),
              ),
            ),
          deleting
              ? const SizedBox(
                  width: 48,
                  height: 48,
                  child: Center(
                    child: SizedBox(
                      width: 18,
                      height: 18,
                      child: CircularProgressIndicator(strokeWidth: 2),
                    ),
                  ),
                )
              : DpadFocusMarker(
                  child: IconButton(
                    tooltip: 'Delete',
                    onPressed: onDelete,
                    icon: const Icon(
                      Icons.delete_outline,
                      color: Colors.white70,
                    ),
                  ),
                ),
        ],
      ),
    );
  }
}

Color _statusColor(String status) {
  switch (status) {
    case 'recording':
      return const Color(0xFFEF4444);
    case 'failed':
      return const Color(0xFFF59E0B);
    case 'completed':
      return const Color(0xFF34D399);
    default:
      return Colors.white70;
  }
}

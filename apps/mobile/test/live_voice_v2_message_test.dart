import 'package:aipal/providers/app_state.dart';
import 'package:aipal/services/live_session.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';

void _mockAudioPlayerChannels() {
  for (final name in [
    'xyz.luan/audioplayers.global',
    'xyz.luan/audioplayers',
  ]) {
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
        .setMockMethodCallHandler(MethodChannel(name), (_) async => null);
  }
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  _mockAudioPlayerChannels();

  group('Live Voice v2 message handling', () {
    test('thinking state clears lastReply before deltas', () async {
      final state = AppState();
      await Future<void>.delayed(Duration.zero);
      state.lastReply = 'stale greeting';

      state.handleLiveV2MessageForTest({'type': 'state', 'state': 'thinking'});
      expect(state.lastReply, isNull);

      state.handleLiveV2MessageForTest({
        'type': 'reply_delta',
        'text': 'Hello',
      });
      expect(state.lastReply, 'Hello');

      state.handleLiveV2MessageForTest({
        'type': 'turn_complete',
        'reply': 'Hello there.',
      });
      expect(state.lastReply, 'Hello there.');
    });

    test('reply_delta does not accumulate stale text across turns', () async {
      final state = AppState();
      await Future<void>.delayed(Duration.zero);
      state.lastReply = 'old turn reply';

      state.handleLiveV2MessageForTest({
        'type': 'transcript_final',
        'text': 'new question',
      });
      expect(state.lastReply, isNull);

      state.handleLiveV2MessageForTest({
        'type': 'reply_delta',
        'text': 'Fresh',
      });
      expect(state.lastReply, 'Fresh');
      expect(state.lastReply, isNot(contains('old turn')));
    });

    test('reply_delta displays assistant text before tts starts', () async {
      final state = AppState();
      await Future<void>.delayed(Duration.zero);

      state.handleLiveV2MessageForTest({
        'type': 'transcript_final',
        'turn_id': 'voice-turn-1',
        'text': 'What should I focus on?',
      });
      state.handleLiveV2MessageForTest({
        'type': 'reply_delta',
        'turn_id': 'voice-turn-1',
        'text': 'Start with the planning task.',
      });

      final assistant = state.companionMessages.firstWhere(
        (message) => message['id'] == 'assistant-voice-turn-1',
      );
      expect(assistant['text'], 'Start with the planning task.');
      expect(assistant['status'], 'streaming');

      state.handleLiveV2MessageForTest({
        'type': 'tts_complete',
        'turn_id': 'voice-turn-1',
        'failed': true,
      });

      final afterTtsFailure = state.companionMessages.firstWhere(
        (message) => message['id'] == 'assistant-voice-turn-1',
      );
      expect(afterTtsFailure['text'], 'Start with the planning task.');
      expect(afterTtsFailure['status'], 'streaming');
    });

    test('terminal events clear active voice state', () async {
      final state = AppState();
      await Future<void>.delayed(Duration.zero);

      for (final eventType in [
        'turn_complete',
        'turn_failed',
        'turn_cancelled',
      ]) {
        state.liveSession.state = LiveState.thinking;
        state.handleLiveV2MessageForTest({
          'type': eventType,
          'turn_id': 'voice-$eventType',
          if (eventType == 'turn_complete') 'reply': 'Done.',
        });
        expect(state.liveSession.state, LiveState.listening);
      }
    });
  });
}

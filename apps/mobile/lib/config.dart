import 'package:flutter/foundation.dart'
    show TargetPlatform, defaultTargetPlatform, kIsWeb, kReleaseMode;

class AppConfig {
  static const appEnv = String.fromEnvironment(
    'APP_ENV',
    defaultValue: kReleaseMode ? 'production' : 'development',
  );
  static const _rawApiBase = String.fromEnvironment(
    'API_BASE_URL',
    defaultValue: '',
  );
  static const _rawWsBase = String.fromEnvironment(
    'WS_BASE_URL',
    defaultValue: '',
  );
  static const _rawMediaBase = String.fromEnvironment(
    'MEDIA_BASE_URL',
    defaultValue: '',
  );
  static const googleOAuthReturnUrl = String.fromEnvironment(
    'GOOGLE_OAUTH_RETURN_URL',
    defaultValue: 'aipal://oauth/google/callback',
  );

  static final String apiBase = normalizeApiBase(
    _rawApiBase.isEmpty ? _defaultApiBase : _rawApiBase,
    environment: appEnv,
  );
  static final String mediaBase = _rawMediaBase.isEmpty
      ? apiBase.replaceFirst(RegExp(r'/api/v2$'), '')
      : normalizeServiceBase(
          _rawMediaBase,
          environment: appEnv,
          expectedSecureScheme: 'https',
          productionName: 'MEDIA_BASE_URL',
        );

  /// Live Voice v2: full-duplex WebSocket + PCM streaming (native).
  static const liveVoiceV2 = bool.fromEnvironment(
    'LIVE_VOICE_V2',
    defaultValue: true,
  );

  /// Production hides raw STT by default. Enable only for QA/debug builds.
  static const showLiveTranscript = bool.fromEnvironment(
    'SHOW_LIVE_TRANSCRIPT',
    defaultValue: false,
  );

  static String wsUrl(String token) {
    final base = _rawWsBase.isEmpty
        ? apiBase
              .replaceFirst('https://', 'wss://')
              .replaceFirst('http://', 'ws://')
        : normalizeServiceBase(
            _rawWsBase,
            environment: appEnv,
            expectedSecureScheme: 'wss',
            productionName: 'WS_BASE_URL',
          );
    return '$base/ws/session?token=$token';
  }

  static String normalizeApiBase(String value, {String environment = appEnv}) {
    var normalized = value.trim();
    if (normalized.endsWith('/')) {
      normalized = normalized.substring(0, normalized.length - 1);
    }
    final uri = Uri.tryParse(normalized);
    if (uri != null && uri.scheme == 'https' && _isLocalhost(uri.host)) {
      normalized = uri.replace(scheme: 'http').toString();
    }
    normalized = normalized.replaceFirst('/pi/v2', '/api/v2');
    if (!normalized.endsWith('/api/v2')) {
      normalized = '$normalized/api/v2';
    }
    _validateProductionUrl(
      normalized,
      environment: environment,
      expectedScheme: 'https',
      name: 'API_BASE_URL',
    );
    return normalized;
  }

  static String normalizeServiceBase(
    String value, {
    required String environment,
    required String expectedSecureScheme,
    required String productionName,
  }) {
    var normalized = value.trim();
    if (normalized.endsWith('/')) {
      normalized = normalized.substring(0, normalized.length - 1);
    }
    if (!normalized.endsWith('/api/v2')) {
      normalized = '$normalized/api/v2';
    }
    _validateProductionUrl(
      normalized,
      environment: environment,
      expectedScheme: expectedSecureScheme,
      name: productionName,
    );
    return normalized;
  }

  static void _validateProductionUrl(
    String value, {
    required String environment,
    required String expectedScheme,
    required String name,
  }) {
    if (environment != 'production') return;
    final uri = Uri.tryParse(value);
    if (uri == null ||
        uri.scheme != expectedScheme ||
        uri.host.isEmpty ||
        _isLocalhost(uri.host)) {
      throw StateError(
        '$name must be a non-local $expectedScheme URL for production builds.',
      );
    }
  }

  static bool _isLocalhost(String host) {
    return host == 'localhost' ||
        host == '127.0.0.1' ||
        host == '0.0.0.0' ||
        host == '::1';
  }

  static String get _defaultApiBase {
    if (!kIsWeb && defaultTargetPlatform == TargetPlatform.android) {
      return 'http://10.0.2.2:8102/api/v2';
    }
    return 'http://127.0.0.1:8102/api/v2';
  }
}

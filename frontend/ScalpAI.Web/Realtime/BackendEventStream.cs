using System.Net.WebSockets;
using System.Text;
using System.Text.Json;
using Microsoft.Extensions.Options;
using ScalpAI.Web.Configuration;

namespace ScalpAI.Web.Realtime;

/// <summary>Fixed, non-sensitive realtime update types this frontend republishes for the signals stream.</summary>
public static class SignalStreamUpdates
{
    public const string Source = "backend-events";
    public const string SignalsChanged = "signals.changed";
    public const string StreamConnected = "signals.stream.connected";
    public const string StreamDisconnected = "signals.stream.disconnected";

    public const string SignalsChangedMessage = "Latest signals changed.";
    public const string StreamConnectedMessage = "Live signal updates connected.";
    public const string StreamDisconnectedMessage = "Live signal updates unavailable.";
}

public enum BackendEventKind
{
    SignalsChanged,
    Heartbeat,
}

/// <summary>Strict parser for the backend's version 1 invalidation messages.</summary>
public static class BackendEventMessage
{
    public const int Version = 1;

    /// <summary>Accepts only <c>{"version":1,"type":"signals.changed"|"heartbeat"}</c>, with no other fields.</summary>
    public static bool TryParse(string? text, out BackendEventKind kind)
    {
        kind = default;
        if (text is null)
        {
            return false;
        }

        try
        {
            using var document = JsonDocument.Parse(text);
            if (document.RootElement.ValueKind != JsonValueKind.Object)
            {
                return false;
            }

            var count = 0;
            int? version = null;
            string? type = null;
            foreach (var property in document.RootElement.EnumerateObject())
            {
                count++;
                if (property.NameEquals("version") && property.Value.ValueKind == JsonValueKind.Number &&
                    property.Value.TryGetInt32(out var parsedVersion))
                {
                    version = parsedVersion;
                }
                else if (property.NameEquals("type") && property.Value.ValueKind == JsonValueKind.String)
                {
                    type = property.Value.GetString();
                }
                else
                {
                    return false;
                }
            }

            if (count != 2 || version != Version)
            {
                return false;
            }

            switch (type)
            {
                case "signals.changed":
                    kind = BackendEventKind.SignalsChanged;
                    return true;
                case "heartbeat":
                    kind = BackendEventKind.Heartbeat;
                    return true;
                default:
                    return false;
            }
        }
        catch (JsonException)
        {
            return false;
        }
    }
}

public static class BackendEventsEndpoint
{
    public const string RelativePath = "api/v1/events";

    /// <summary>
    /// Derives <c>ws</c>/<c>wss</c> from the HTTP(S) backend base URL, keeping any base path prefix and
    /// dropping user info, query and fragment.
    /// </summary>
    public static Uri FromBackendBaseUrl(Uri baseUrl)
    {
        ArgumentNullException.ThrowIfNull(baseUrl);
        if (!baseUrl.IsAbsoluteUri || (baseUrl.Scheme != Uri.UriSchemeHttp && baseUrl.Scheme != Uri.UriSchemeHttps))
        {
            throw new ArgumentException("The backend base URL must be an absolute HTTP or HTTPS URL.", nameof(baseUrl));
        }

        var builder = new UriBuilder(baseUrl)
        {
            Scheme = baseUrl.Scheme == Uri.UriSchemeHttps ? "wss" : "ws",
            UserName = string.Empty,
            Password = string.Empty,
            Query = string.Empty,
            Fragment = string.Empty,
        };
        if (baseUrl.IsDefaultPort)
        {
            builder.Port = -1;
        }

        var path = builder.Path.EndsWith('/') ? builder.Path : builder.Path + "/";
        builder.Path = path + RelativePath;
        return builder.Uri;
    }
}

/// <summary>Raised for frames this consumer refuses: binary, oversized or invalid UTF-8.</summary>
public sealed class BackendEventProtocolException : Exception
{
    public BackendEventProtocolException()
        : base("The backend event stream sent an unsupported frame.")
    {
    }
}

public interface IBackendEventConnection : IAsyncDisposable
{
    /// <summary>Receives one complete text message, or <c>null</c> when the server closed the stream.</summary>
    Task<string?> ReceiveTextAsync(int maxMessageBytes, CancellationToken cancellationToken);
}

public interface IBackendEventConnectionFactory
{
    Task<IBackendEventConnection> ConnectAsync(Uri endpoint, string token, CancellationToken cancellationToken);
}

public sealed class ClientWebSocketConnectionFactory : IBackendEventConnectionFactory
{
    public async Task<IBackendEventConnection> ConnectAsync(Uri endpoint, string token, CancellationToken cancellationToken)
    {
        var socket = new ClientWebSocket();
        try
        {
            // The secret travels only in this server-side handshake header, never in the URL.
            socket.Options.SetRequestHeader("Authorization", "Bearer " + token);
            await socket.ConnectAsync(endpoint, cancellationToken);
            return new ClientWebSocketConnection(socket);
        }
        catch
        {
            socket.Dispose();
            throw;
        }
    }

    private sealed class ClientWebSocketConnection(ClientWebSocket socket) : IBackendEventConnection
    {
        private static readonly UTF8Encoding StrictUtf8 = new(encoderShouldEmitUTF8Identifier: false, throwOnInvalidBytes: true);

        public async Task<string?> ReceiveTextAsync(int maxMessageBytes, CancellationToken cancellationToken)
        {
            var buffer = new byte[maxMessageBytes];
            var length = 0;
            while (true)
            {
                var result = await socket.ReceiveAsync(buffer.AsMemory(length), cancellationToken);
                if (result.MessageType == WebSocketMessageType.Close)
                {
                    return null;
                }

                if (result.MessageType != WebSocketMessageType.Text)
                {
                    throw new BackendEventProtocolException();
                }

                length += result.Count;
                if (result.EndOfMessage)
                {
                    try
                    {
                        return StrictUtf8.GetString(buffer, 0, length);
                    }
                    catch (DecoderFallbackException)
                    {
                        throw new BackendEventProtocolException();
                    }
                }

                if (length == buffer.Length)
                {
                    throw new BackendEventProtocolException();
                }
            }
        }

        public async ValueTask DisposeAsync()
        {
            try
            {
                if (socket.State is WebSocketState.Open or WebSocketState.CloseReceived)
                {
                    using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(2));
                    await socket.CloseOutputAsync(WebSocketCloseStatus.NormalClosure, null, timeout.Token);
                }
            }
            catch (Exception exception) when (exception is WebSocketException or OperationCanceledException or ObjectDisposedException)
            {
            }
            finally
            {
                socket.Dispose();
            }
        }
    }
}

public enum BackendEventStreamState
{
    Disabled,
    Connecting,
    Connected,
    Disconnected,
}

/// <summary>Current stream connectivity, readable by newly opened circuits without waiting for an event.</summary>
public interface IBackendEventStreamStatus
{
    BackendEventStreamState State { get; }
}

public sealed class BackendEventStreamStatus(IOptions<BackendEventsOptions> options) : IBackendEventStreamStatus
{
    private int _state = (int)(options.Value.Enabled ? BackendEventStreamState.Connecting : BackendEventStreamState.Disabled);

    public BackendEventStreamState State => (BackendEventStreamState)Volatile.Read(ref _state);

    /// <summary>Sets the state and returns whether it changed.</summary>
    public bool Set(BackendEventStreamState state) => Interlocked.Exchange(ref _state, (int)state) != (int)state;
}

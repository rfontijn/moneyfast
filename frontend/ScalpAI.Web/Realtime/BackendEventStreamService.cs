using Microsoft.Extensions.Options;
using ScalpAI.Web.Configuration;
using ScalpAI.Web.Models;
using ScalpAI.Web.Services;

namespace ScalpAI.Web.Realtime;

/// <summary>
/// The single per-process consumer of the backend invalidation stream. It never forwards backend
/// payloads: valid <c>signals.changed</c> messages and connectivity changes are republished as fixed,
/// non-sensitive <see cref="RealtimeUpdate"/> values; heartbeats only keep the connection alive.
/// </summary>
public partial class BackendEventStreamService(
    IOptions<BackendEventsOptions> options,
    IOptions<BackendOptions> backendOptions,
    IBackendEventConnectionFactory connectionFactory,
    BackendEventStreamStatus status,
    IRealtimeUpdatePublisher publisher,
    TimeProvider timeProvider,
    ILogger<BackendEventStreamService> logger) : BackgroundService
{
    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        var settings = options.Value;
        if (!settings.Enabled)
        {
            status.Set(BackendEventStreamState.Disabled);
            return;
        }

        // Do not hold up host startup with the first connection attempt.
        await Task.Yield();
        var endpoint = BackendEventsEndpoint.FromBackendBaseUrl(backendOptions.Value.BaseUrl!);
        var failures = 0;
        while (!stoppingToken.IsCancellationRequested)
        {
            bool received;
            try
            {
                received = await RunConnectionAsync(endpoint, settings, stoppingToken);
            }
            catch (OperationCanceledException) when (stoppingToken.IsCancellationRequested)
            {
                break;
            }

            failures = received ? 1 : failures + 1;
            await SetStateAsync(BackendEventStreamState.Disconnected, stoppingToken);
            try
            {
                await DelayAsync(ReconnectDelay(failures, settings.MaxReconnectDelaySeconds), stoppingToken);
            }
            catch (OperationCanceledException) when (stoppingToken.IsCancellationRequested)
            {
                break;
            }
        }

        status.Set(BackendEventStreamState.Disconnected);
    }

    /// <summary>Exponential backoff of 1, 2, 4, ... seconds, capped at the configured maximum.</summary>
    public static TimeSpan ReconnectDelay(int consecutiveFailures, int maxDelaySeconds)
    {
        var exponent = Math.Clamp(consecutiveFailures - 1, 0, 16);
        return TimeSpan.FromSeconds(Math.Min(1 << exponent, maxDelaySeconds));
    }

    protected virtual Task DelayAsync(TimeSpan delay, CancellationToken cancellationToken) =>
        Task.Delay(delay, timeProvider, cancellationToken);

    /// <summary>Runs one connection until it ends; returns whether any valid message was received.</summary>
    private async Task<bool> RunConnectionAsync(Uri endpoint, BackendEventsOptions settings, CancellationToken stoppingToken)
    {
        IBackendEventConnection connection;
        using (var connectTimeout = CancellationTokenSource.CreateLinkedTokenSource(stoppingToken))
        {
            connectTimeout.CancelAfter(TimeSpan.FromSeconds(settings.ConnectTimeoutSeconds));
            try
            {
                connection = await connectionFactory.ConnectAsync(endpoint, settings.Token!, connectTimeout.Token);
            }
            catch (OperationCanceledException) when (!stoppingToken.IsCancellationRequested)
            {
                LogConnectionEnded("ConnectTimeout");
                return false;
            }
            catch (Exception exception) when (exception is not OperationCanceledException)
            {
                // Only the type is logged: messages can contain host details.
                LogConnectionEnded(exception.GetType().Name);
                return false;
            }
        }

        var received = false;
        await using (connection)
        {
            try
            {
                while (true)
                {
                    string? text;
                    using (var receiveTimeout = CancellationTokenSource.CreateLinkedTokenSource(stoppingToken))
                    {
                        receiveTimeout.CancelAfter(TimeSpan.FromSeconds(settings.ReceiveTimeoutSeconds));
                        try
                        {
                            text = await connection.ReceiveTextAsync(settings.MaxMessageBytes, receiveTimeout.Token);
                        }
                        catch (OperationCanceledException) when (!stoppingToken.IsCancellationRequested)
                        {
                            LogConnectionEnded("ReceiveTimeout");
                            return received;
                        }
                    }

                    if (text is null)
                    {
                        LogConnectionEnded("ClosedByServer");
                        return received;
                    }

                    if (!BackendEventMessage.TryParse(text, out var kind))
                    {
                        LogConnectionEnded("InvalidMessage");
                        return received;
                    }

                    if (!received)
                    {
                        received = true;
                        await SetStateAsync(BackendEventStreamState.Connected, stoppingToken);
                    }

                    if (kind == BackendEventKind.SignalsChanged)
                    {
                        await PublishAsync(
                            SignalStreamUpdates.SignalsChanged, SignalStreamUpdates.SignalsChangedMessage, stoppingToken);
                    }
                }
            }
            catch (Exception exception) when (exception is not OperationCanceledException)
            {
                LogConnectionEnded(exception.GetType().Name);
                return received;
            }
        }
    }

    private async Task SetStateAsync(BackendEventStreamState state, CancellationToken stoppingToken)
    {
        if (!status.Set(state) || stoppingToken.IsCancellationRequested)
        {
            return;
        }

        LogStateChanged(state);
        if (state == BackendEventStreamState.Connected)
        {
            await PublishAsync(SignalStreamUpdates.StreamConnected, SignalStreamUpdates.StreamConnectedMessage, stoppingToken);
        }
        else if (state == BackendEventStreamState.Disconnected)
        {
            await PublishAsync(SignalStreamUpdates.StreamDisconnected, SignalStreamUpdates.StreamDisconnectedMessage, stoppingToken);
        }
    }

    private async Task PublishAsync(string type, string message, CancellationToken stoppingToken)
    {
        try
        {
            await publisher.PublishAsync(
                new RealtimeUpdate(type, message, timeProvider.GetUtcNow(), SignalStreamUpdates.Source), stoppingToken);
        }
        catch (Exception exception) when (exception is not OperationCanceledException)
        {
            LogPublishFailed(type, exception.GetType().Name);
        }
    }

    [LoggerMessage(EventId = 3000, Level = LogLevel.Warning,
        Message = "Backend event stream connection ended ({Reason}); reconnecting with backoff")]
    private partial void LogConnectionEnded(string reason);

    [LoggerMessage(EventId = 3001, Level = LogLevel.Information,
        Message = "Backend event stream is {State}")]
    private partial void LogStateChanged(BackendEventStreamState state);

    [LoggerMessage(EventId = 3002, Level = LogLevel.Warning,
        Message = "Republishing backend event {UpdateType} failed ({ErrorType})")]
    private partial void LogPublishFailed(string updateType, string errorType);
}

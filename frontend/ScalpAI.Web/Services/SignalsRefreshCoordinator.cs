using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;
using ScalpAI.Web.Realtime;

namespace ScalpAI.Web.Services;

/// <summary>Immutable view of the signals dashboard; replaced as a whole on every change.</summary>
/// <param name="Snapshot">The last successfully loaded snapshot, kept visible after later failures.</param>
/// <param name="VerifiedAt">When <paramref name="Snapshot"/> was loaded.</param>
/// <param name="IsCurrent">
/// False when invalidated, a later refresh failed or the live stream was lost after it loaded: the snapshot is then
/// only the last known state and must not be presented as current.
/// </param>
/// <param name="LastError">The error of the most recent refresh, or null if it succeeded.</param>
/// <param name="IsLoading">A request is in flight.</param>
/// <param name="StreamState">Live update connectivity at the time of this view.</param>
public sealed record SignalsViewState(
    LatestSignalsResponse? Snapshot,
    DateTimeOffset? VerifiedAt,
    bool IsCurrent,
    BackendApiError? LastError,
    bool IsLoading,
    BackendEventStreamState StreamState);

/// <summary>
/// Loads the latest signals for one dashboard instance. Requests are coalesced: at most one GET is in
/// flight, and invalidations arriving meanwhile cause exactly one follow-up GET. A failed refresh is
/// retried a bounded number of times while the live stream is connected; there is no polling.
/// </summary>
public sealed class SignalsRefreshCoordinator : IAsyncDisposable
{
    public static readonly IReadOnlyList<TimeSpan> DefaultRetryDelays =
        [TimeSpan.FromSeconds(2), TimeSpan.FromSeconds(5), TimeSpan.FromSeconds(10), TimeSpan.FromSeconds(20), TimeSpan.FromSeconds(30)];

    private readonly Func<CancellationToken, Task<BackendApiResult<LatestSignalsResponse>>> _fetch;
    private readonly Func<Task> _changed;
    private readonly IBackendEventStreamStatus _streamStatus;
    private readonly TimeProvider _timeProvider;
    private readonly IReadOnlyList<TimeSpan> _retryDelays;
    private readonly Func<TimeSpan, CancellationToken, Task> _delay;
    private readonly CancellationTokenSource _disposal = new();
    private readonly Lock _gate = new();

    private SignalsViewState _state;
    private Task _loop = Task.CompletedTask;
    private bool _running;
    private bool _pending;
    private long _streamEpoch;
    private int _retryAttempt;
    private CancellationTokenSource? _retry;
    private Task _retryTask = Task.CompletedTask;

    public SignalsRefreshCoordinator(
        Func<CancellationToken, Task<BackendApiResult<LatestSignalsResponse>>> fetch,
        Func<Task> changed,
        IBackendEventStreamStatus streamStatus,
        TimeProvider timeProvider,
        IReadOnlyList<TimeSpan>? retryDelays = null,
        Func<TimeSpan, CancellationToken, Task>? delay = null)
    {
        _fetch = fetch;
        _changed = changed;
        _streamStatus = streamStatus;
        _timeProvider = timeProvider;
        _retryDelays = retryDelays ?? DefaultRetryDelays;
        _delay = delay ?? ((wait, token) => Task.Delay(wait, timeProvider, token));
        _state = new(null, null, false, null, false, streamStatus.State);
    }

    public SignalsViewState State => Volatile.Read(ref _state);

    /// <summary>Requests a reload (initial load, manual refresh or invalidation).</summary>
    public void RequestRefresh() => RequestRefresh(isRetry: false);

    /// <summary>Applies a realtime update; unrelated update types are ignored.</summary>
    public void Handle(RealtimeUpdate update)
    {
        switch (update.Type)
        {
            case SignalStreamUpdates.SignalsChanged:
                RequestRefresh(isRetry: false, invalidate: true);
                break;
            case SignalStreamUpdates.StreamConnected:
                UpdateState(state => state with { StreamState = _streamStatus.State });
                break;
            case SignalStreamUpdates.StreamDisconnected:
                lock (_gate)
                {
                    _streamEpoch++;
                    CancelRetry();
                }

                // A snapshot loaded while live updates worked is now only the last known state.
                UpdateState(state => state with { IsCurrent = false, StreamState = _streamStatus.State });
                break;
        }
    }

    private void RequestRefresh(bool isRetry, bool invalidate = false)
    {
        lock (_gate)
        {
            if (_disposal.IsCancellationRequested)
            {
                return;
            }

            if (invalidate)
            {
                _streamEpoch++;
                _state = _state with { IsCurrent = false };
            }

            if (!isRetry)
            {
                _retryAttempt = 0;
                CancelRetry();
            }

            if (_running)
            {
                _pending = true;
            }
            else
            {
                _running = true;
                _pending = false;
                _loop = Task.Run(RunLoopAsync);
            }
        }

        if (invalidate)
        {
            _ = NotifySafelyAsync();
        }
    }

    private async Task RunLoopAsync()
    {
        var token = _disposal.Token;
        try
        {
            while (true)
            {
                long epoch;
                lock (_gate)
                {
                    _pending = false;
                    epoch = _streamEpoch;
                }

                await UpdateStateAndNotifyAsync(state => state with { IsLoading = true, StreamState = _streamStatus.State });
                var result = await _fetch(token);
                token.ThrowIfCancellationRequested();
                await ApplyAsync(result, epoch);

                lock (_gate)
                {
                    if (!_pending || _disposal.IsCancellationRequested)
                    {
                        _running = false;
                        return;
                    }
                }
            }
        }
        catch (OperationCanceledException) when (token.IsCancellationRequested)
        {
            lock (_gate)
            {
                _running = false;
            }
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            // The API client already maps transport and contract failures; anything else must still
            // leave the dashboard in a visible, non-current error state rather than a stuck loader.
            lock (_gate)
            {
                _running = false;
                _state = _state with
                {
                    IsCurrent = false,
                    IsLoading = false,
                    LastError = new BackendApiError(BackendApiErrorKind.InvalidResponse),
                };
            }

            await NotifySafelyAsync();
        }
    }

    private async Task ApplyAsync(BackendApiResult<LatestSignalsResponse> result, long epoch)
    {
        bool scheduleRetry;
        TimeSpan retryDelay = default;
        lock (_gate)
        {
            var streamState = _streamStatus.State;
            if (result.Value is { } snapshot)
            {
                _retryAttempt = 0;
                // A fetch started before an invalidation or stream loss cannot verify the current state.
                var current = epoch == _streamEpoch;
                _state = new(snapshot, _timeProvider.GetUtcNow(), current, null, false, streamState);
                scheduleRetry = false;
            }
            else
            {
                _state = _state with { IsCurrent = false, LastError = result.Error, IsLoading = false, StreamState = streamState };
                scheduleRetry = streamState == BackendEventStreamState.Connected && !_pending &&
                                _retryAttempt < _retryDelays.Count;
                if (scheduleRetry)
                {
                    retryDelay = _retryDelays[_retryAttempt++];
                    CancelRetry();
                    _retry = CancellationTokenSource.CreateLinkedTokenSource(_disposal.Token);
                    _retryTask = RetryAfterAsync(retryDelay, _retry.Token);
                }
            }
        }

        await NotifySafelyAsync();
    }

    private async Task RetryAfterAsync(TimeSpan delay, CancellationToken cancellationToken)
    {
        try
        {
            await _delay(delay, cancellationToken);
        }
        catch (OperationCanceledException)
        {
            return;
        }

        if (!cancellationToken.IsCancellationRequested && _streamStatus.State == BackendEventStreamState.Connected)
        {
            RequestRefresh(isRetry: true);
        }
    }

    private void CancelRetry()
    {
        _retry?.Cancel();
        _retry?.Dispose();
        _retry = null;
    }

    private void UpdateState(Func<SignalsViewState, SignalsViewState> change)
    {
        lock (_gate)
        {
            _state = change(_state);
        }

        _ = NotifySafelyAsync();
    }

    private async Task UpdateStateAndNotifyAsync(Func<SignalsViewState, SignalsViewState> change)
    {
        lock (_gate)
        {
            _state = change(_state);
        }

        await NotifySafelyAsync();
    }

    private async Task NotifySafelyAsync()
    {
        try
        {
            await NotifyAsync();
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
        }
    }

    private Task NotifyAsync() => _disposal.IsCancellationRequested ? Task.CompletedTask : _changed();

    public async ValueTask DisposeAsync()
    {
        Task loop;
        Task retry;
        lock (_gate)
        {
            if (_disposal.IsCancellationRequested)
            {
                return;
            }

            _disposal.Cancel();
            CancelRetry();
            loop = _loop;
            retry = _retryTask;
        }

        try
        {
            await Task.WhenAll(loop, retry);
        }
        catch (Exception exception) when (exception is OperationCanceledException or ObjectDisposedException)
        {
        }

        _disposal.Dispose();
    }
}

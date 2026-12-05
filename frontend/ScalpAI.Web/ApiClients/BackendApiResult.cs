namespace ScalpAI.Web.ApiClients;

public enum BackendApiErrorKind
{
    ConnectionFailed,
    Timeout,
    UnexpectedStatus,
    InvalidResponse,
}

/// <param name="Code">
/// A known, non-sensitive backend reason code (for example <c>scanner_disabled</c>); never raw body text.
/// </param>
public sealed record BackendApiError(BackendApiErrorKind Kind, int? StatusCode = null, string? Code = null)
{
    public string Describe() => Kind switch
    {
        BackendApiErrorKind.ConnectionFailed => "Backend unreachable",
        BackendApiErrorKind.Timeout => "Backend request timed out",
        BackendApiErrorKind.UnexpectedStatus => $"Backend returned HTTP {StatusCode}",
        BackendApiErrorKind.InvalidResponse => "Backend returned an invalid response",
        _ => "Backend request failed",
    };
}

public sealed class BackendApiResult<T>
    where T : class
{
    private BackendApiResult(T? value, BackendApiError? error)
    {
        Value = value;
        Error = error;
    }

    public T? Value { get; }

    public BackendApiError? Error { get; }

    public bool IsSuccess => Error is null;

    public static BackendApiResult<T> Success(T value) => new(value, null);

    public static BackendApiResult<T> Failure(BackendApiError error) => new(null, error);
}

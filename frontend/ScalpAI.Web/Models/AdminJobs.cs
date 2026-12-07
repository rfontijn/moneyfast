using System.Text.RegularExpressions;

namespace ScalpAI.Web.Models;

public enum AdminJobErrorKind
{
    Unauthorized,
    // The route is absent, for example because the backend feature flag is off.
    EndpointUnavailable,
    UnknownJob,
    Conflict,
    Unprocessable,
    Unavailable,
    UnexpectedStatus,
    ConnectionFailed,
    Timeout,
    InvalidResponse,
}

// Only a whitelisted backend code is kept, never raw response text.
public sealed record AdminJobError(
    AdminJobErrorKind Kind,
    int? StatusCode = null,
    string? Code = null,
    bool IsUncertain = false);

public sealed class AdminJobResult<T> where T : class
{
    private AdminJobResult(T? value, bool created, AdminJobError? error)
    {
        Value = value;
        Created = created;
        Error = error;
    }

    public T? Value { get; }

    // True only when the backend answered 202 to a start request: a new job was accepted.
    public bool Created { get; }

    public AdminJobError? Error { get; }

    public bool IsSuccess => Error is null;

    internal static AdminJobResult<T> Success(T value, bool created = false) => new(value, created, null);

    internal static AdminJobResult<T> Failure(AdminJobError error) => new(null, false, error);
}

// Exact decimal values travel as strings; they are never parsed into float, double or .NET decimal.
public static partial class DecimalText
{
    public const int MaxRequestLength = 160;
    private const int MaxResponseLength = 1024;

    public static bool IsValidRequestValue(string? value) =>
        value is { Length: > 0 and <= MaxRequestLength } && Format().IsMatch(value);

    internal static bool IsValidResponseValue(string? value) =>
        value is { Length: > 0 and <= MaxResponseLength } && Format().IsMatch(value);

    // Python may serialise a non-negative Decimal as negative zero, such as "-0" or "-0E-8".
    internal static bool IsValidNonNegativeResponseValue(string? value) =>
        IsValidResponseValue(value) &&
        (value![0] != '-' || value.TakeWhile(c => c is not ('e' or 'E')).All(c => c is '-' or '0' or '.'));

    internal static bool IsValidOptionalResponseValue(string? value, bool nonNegative = false) =>
        value is null || (nonNegative ? IsValidNonNegativeResponseValue(value) : IsValidResponseValue(value));

    [GeneratedRegex(@"\A[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\z",
        RegexOptions.CultureInvariant)]
    private static partial Regex Format();
}

internal static partial class AdminJobValues
{
    internal static bool IsUtc(DateTimeOffset value) => value.Offset == TimeSpan.Zero;

    internal static bool IsUtc(DateTimeOffset? value) => value is null || IsUtc(value.Value);

    internal static bool IsMarket(string? value) => value is not null && Market().IsMatch(value);

    internal static bool IsCode(string? value) => value is not null && Code().IsMatch(value);

    [GeneratedRegex(@"\A[A-Z0-9]{1,20}-[A-Z0-9]{1,20}\z", RegexOptions.CultureInvariant)]
    private static partial Regex Market();

    [GeneratedRegex(@"\A[a-z][a-z0-9_-]{0,63}\z", RegexOptions.CultureInvariant)]
    private static partial Regex Code();
}

using System.ComponentModel.DataAnnotations;
using System.Text.RegularExpressions;

namespace ScalpAI.Web.Configuration;

/// <summary>
/// Opt-in, server-side consumer of the backend's read-only invalidation stream (<c>/api/v1/events</c>).
/// <see cref="Token"/> is a server-to-server secret: supply it only through environment variables or
/// user secrets, never in committed configuration. It is sent only in the Authorization header.
/// </summary>
public sealed partial class BackendEventsOptions
{
    public const string SectionName = "BackendEvents";

    public bool Enabled { get; set; }

    public string? Token { get; set; }

    [Range(1, 30)]
    public int ConnectTimeoutSeconds { get; set; } = 10;

    /// <summary>Maximum time without a valid message; the backend sends a heartbeat at least every 15 s.</summary>
    [Range(20, 45)]
    public int ReceiveTimeoutSeconds { get; set; } = 45;

    [Range(256, 16384)]
    public int MaxMessageBytes { get; set; } = 1024;

    [Range(1, 60)]
    public int MaxReconnectDelaySeconds { get; set; } = 30;

    /// <summary>Fails closed: an enabled stream needs a generated 43-256 character URL-safe token.</summary>
    public static bool HasValidToken(BackendEventsOptions options) =>
        !options.Enabled || (options.Token is { } token && TokenFormat().IsMatch(token));

    // \z, not $: $ also matches before a trailing newline.
    [GeneratedRegex(@"^[A-Za-z0-9_-]{43,256}\z", RegexOptions.CultureInvariant)]
    private static partial Regex TokenFormat();
}

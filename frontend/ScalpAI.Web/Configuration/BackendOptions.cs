using System.ComponentModel.DataAnnotations;

namespace ScalpAI.Web.Configuration;

public sealed class BackendOptions
{
    public const string SectionName = "Backend";

    [Required]
    public Uri? BaseUrl { get; set; }

    [Range(1, 60)]
    public int TimeoutSeconds { get; set; } = 8;

    public static bool HasHttpBaseUrl(BackendOptions options) =>
        options.BaseUrl is { IsAbsoluteUri: true } url &&
        (url.Scheme == Uri.UriSchemeHttp || url.Scheme == Uri.UriSchemeHttps);
}

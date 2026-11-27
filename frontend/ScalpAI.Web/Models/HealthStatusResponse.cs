using System.Text.Json.Serialization;

namespace ScalpAI.Web.Models;

/// <summary>Mirrors the backend <c>HealthResponse</c> contract from <c>/api/v1/health/*</c>.</summary>
public sealed record HealthStatusResponse([property: JsonRequired] string Status)
{
    public const string Ok = "ok";

    public bool IsOk => Status == Ok;
}

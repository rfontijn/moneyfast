FROM mcr.microsoft.com/dotnet/sdk:10.0 AS source
WORKDIR /src
COPY frontend/ScalpAI.Web/ScalpAI.Web.csproj frontend/ScalpAI.Web/
RUN dotnet restore frontend/ScalpAI.Web/ScalpAI.Web.csproj
COPY frontend/ScalpAI.Web/ frontend/ScalpAI.Web/

FROM source AS publish
RUN dotnet publish frontend/ScalpAI.Web/ScalpAI.Web.csproj \
    --configuration Release --no-restore --output /app/publish /p:UseAppHost=false

FROM source AS development
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src/frontend/ScalpAI.Web
ENV DOTNET_USE_POLLING_FILE_WATCHER=1 \
    DOTNET_WATCH_SUPPRESS_LAUNCH_BROWSER=1
EXPOSE 8080
ENTRYPOINT ["dotnet", "watch", "--project", "ScalpAI.Web.csproj", "--non-interactive", "run", "--no-launch-profile"]

FROM mcr.microsoft.com/dotnet/aspnet:10.0 AS runtime
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=publish /app/publish ./
USER $APP_UID
EXPOSE 8080
ENTRYPOINT ["dotnet", "ScalpAI.Web.dll"]

using System.Reflection;
using System.Runtime.InteropServices;
using Newtonsoft.Json;
using SCIA.OpenAPI;
using SciaEnvironment = SCIA.OpenAPI.Environment;

internal static class Program
{
static int Main(string[] args)
{
    try
    {
        var options = Options.Parse(args);
        ConfigureAssemblyResolution(options.OpenApiDir);

        return options.Command switch
        {
            "probe" => Probe(options),
            "import" => ImportSaf(options),
            "update" => UpdateProjectFromSaf(options),
            _ => Fail($"Unknown command '{options.Command}'. Use probe, import, or update."),
        };
    }
    catch (Exception ex)
    {
        WriteJson(new
        {
            ok = false,
            error = ex.Message,
            exception = ex.GetType().FullName,
            stack = ex.ToString(),
        });
        return 1;
    }
}

static void ConfigureAssemblyResolution(string openApiDir)
{
    AppDomain.CurrentDomain.AssemblyResolve += (_, args) =>
    {
        var assemblyName = new AssemblyName(args.Name);
        var candidate = Path.Combine(openApiDir, assemblyName.Name + ".dll");
        return File.Exists(candidate)
            ? Assembly.LoadFrom(candidate)
            : null;
    };
}

static int Probe(Options options)
{
    var sciaOpenApiDll = Path.Combine(options.OpenApiDir, "SCIA.OpenAPI.dll");
    var admDll = Path.Combine(options.OpenApiDir, "ModelExchanger.AnalysisDataModel.dll");
    WriteJson(new
    {
        ok = File.Exists(sciaOpenApiDll),
        command = "probe",
        scia_system_path = options.SciaSystemPath,
        openapi_dir = options.OpenApiDir,
        api_version = options.ApiVersion,
        scia_openapi_dll = sciaOpenApiDll,
        scia_openapi_exists = File.Exists(sciaOpenApiDll),
        adm_dll = admDll,
        adm_exists = File.Exists(admDll),
        bridge_runtime = System.Environment.Version.ToString(),
    });
    return File.Exists(sciaOpenApiDll) ? 0 : 1;
}

static int ImportSaf(Options options)
{
    RequireFile(options.SafPath, "--saf");
    if (options.DryRun)
    {
        WriteJson(new
        {
            ok = true,
            command = "import",
            dry_run = true,
            saf = options.SafPath,
            scia_system_path = options.SciaSystemPath,
            api_version = options.ApiVersion,
        });
        return 0;
    }

    using var env = CreateEnvironment(options);
    RunScia(env, options);
    var project = env.ImportProjectFromFile(SciaEnvironment.TypeOfExtProject.TypeAEF, options.SafPath!, out var projectId);
    WriteJson(new
    {
        ok = true,
        command = "import",
        saf = options.SafPath,
        project_id = projectId.ReturnString(),
        model_attached = project.Model != null,
    });
    CloseIfRequested(project, options);
    return 0;
}

static int UpdateProjectFromSaf(Options options)
{
    RequireFile(options.SafPath, "--saf");
    RequireFile(options.EsaPath, "--esa");
    if (options.DryRun)
    {
        WriteJson(new
        {
            ok = true,
            command = "update",
            dry_run = true,
            esa = options.EsaPath,
            saf = options.SafPath,
            scia_system_path = options.SciaSystemPath,
            api_version = options.ApiVersion,
        });
        return 0;
    }

    using var env = CreateEnvironment(options);
    RunScia(env, options);
    var project = env.OpenProject(options.EsaPath!);
    env.UpdateProject(SciaEnvironment.TypeOfExtProject.TypeAEF, options.SafPath!, project.ProjectID);
    project.Model.RefreshModel_FromSCIAEngineer();
    WriteJson(new
    {
        ok = true,
        command = "update",
        esa = options.EsaPath,
        saf = options.SafPath,
        project_id = project.ProjectID.ReturnString(),
    });
    CloseIfRequested(project, options);
    return 0;
}

static SciaEnvironment CreateEnvironment(Options options)
{
    Directory.CreateDirectory(options.TempPath);
    var currentPath = System.Environment.GetEnvironmentVariable("PATH") ?? "";
    var extraPath = options.SciaSystemPath + Path.PathSeparator + options.OpenApiDir;
    if (currentPath.IndexOf(options.SciaSystemPath, StringComparison.OrdinalIgnoreCase) < 0)
    {
        System.Environment.SetEnvironmentVariable("PATH", extraPath + Path.PathSeparator + currentPath);
    }
    SetDllDirectory(options.SciaSystemPath);
    Directory.SetCurrentDirectory(options.SciaSystemPath);
    return new SciaEnvironment(options.SciaSystemPath, options.TempPath, options.ApiVersion);
}

static void RunScia(SciaEnvironment env, Options options)
{
    var mode = options.Visible
        ? SciaEnvironment.GuiMode.ShowWindowShowNormal
        : SciaEnvironment.GuiMode.ShowWindowShowMinimized;
    if (!env.RunSCIAEngineer(mode))
    {
        throw new InvalidOperationException("SCIA Engineer did not start successfully.");
    }
}

static void CloseIfRequested(EsaProject project, Options options)
{
    if (!options.CloseProject)
    {
        return;
    }
    var mode = options.SaveOnClose ? SaveMode.SaveChangesYes : SaveMode.SaveChangesNo;
    project.CloseProject(mode);
}

static void RequireFile(string? path, string optionName)
{
    if (string.IsNullOrWhiteSpace(path))
    {
        throw new ArgumentException($"{optionName} is required.");
    }
    if (!File.Exists(path))
    {
        throw new FileNotFoundException($"{optionName} file not found.", path);
    }
}

static int Fail(string message)
{
    WriteJson(new { ok = false, error = message });
    return 2;
}

static void WriteJson(object payload)
{
    Console.WriteLine(JsonConvert.SerializeObject(payload, Formatting.Indented));
}

[DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
static extern bool SetDllDirectory(string lpPathName);

sealed class Options
{
    public string Command { get; private set; } = "probe";
    public string SciaSystemPath { get; private set; } = DefaultSciaSystemPath();
    public string OpenApiDir { get; private set; } = "";
    public string ApiVersion { get; private set; } = "1.0.0.0";
    public string TempPath { get; private set; } = Path.Combine(Path.GetTempPath(), "dap_scia_openapi");
    public string? SafPath { get; private set; }
    public string? EsaPath { get; private set; }
    public bool Visible { get; private set; }
    public bool DryRun { get; private set; }
    public bool CloseProject { get; private set; }
    public bool SaveOnClose { get; private set; }

    public static Options Parse(string[] args)
    {
        var map = new Dictionary<string, string?>(StringComparer.OrdinalIgnoreCase);
        var command = args.Length > 0 && !args[0].StartsWith("--", StringComparison.Ordinal)
            ? args[0].ToLowerInvariant()
            : "probe";

        for (var i = command == "probe" && args.Length > 0 && args[0].StartsWith("--", StringComparison.Ordinal) ? 0 : 1; i < args.Length; i++)
        {
            var token = args[i];
            if (!token.StartsWith("--", StringComparison.Ordinal))
            {
                throw new ArgumentException($"Unexpected argument '{token}'.");
            }
            var key = token.Substring(2);
            if (IsFlag(key))
            {
                map[key] = "true";
                continue;
            }
            if (i + 1 >= args.Length)
            {
                throw new ArgumentException($"Option '{token}' needs a value.");
            }
            map[key] = args[++i];
        }

        var systemPath = FullPath(Get(map, "scia-path") ?? DefaultSciaSystemPath());
        var openApiDir = FullPath(Get(map, "openapi-dir") ?? Path.Combine(systemPath, "OpenAPI_dll"));
        return new Options
        {
            Command = command,
            SciaSystemPath = systemPath,
            OpenApiDir = openApiDir,
            ApiVersion = Get(map, "api-version") ?? "1.0.0.0",
            TempPath = FullPath(Get(map, "temp") ?? Path.Combine(Path.GetTempPath(), "dap_scia_openapi")),
            SafPath = OptionalFullPath(Get(map, "saf")),
            EsaPath = OptionalFullPath(Get(map, "esa")),
            Visible = Has(map, "visible"),
            DryRun = Has(map, "dry-run"),
            CloseProject = Has(map, "close"),
            SaveOnClose = Has(map, "save"),
        };
    }

    static bool IsFlag(string key) => key is "visible" or "dry-run" or "close" or "save";
    static bool Has(Dictionary<string, string?> map, string key) => map.ContainsKey(key);
    static string? Get(Dictionary<string, string?> map, string key) => map.TryGetValue(key, out var value) ? value : null;
    static string FullPath(string path) => Path.GetFullPath(System.Environment.ExpandEnvironmentVariables(path));
    static string? OptionalFullPath(string? path)
    {
        if (string.IsNullOrWhiteSpace(path))
        {
            return null;
        }
        return FullPath(path!);
    }

    static string DefaultSciaSystemPath()
    {
        var candidates = new[]
        {
            @"C:\Program Files\SCIA\Engineer26.0",
            @"C:\Program Files\SCIA\Engineer25.0",
            @"C:\Program Files\SCIA\Engineer24.0",
            @"C:\Program Files\SCIA\Engineer22.1",
            @"C:\Program Files\SCIA\Engineer22.0",
            @"C:\Program Files\SCIA\Engineer21.1",
            @"C:\Program Files\SCIA\Engineer19.1",
        };
        var found = candidates.FirstOrDefault(Directory.Exists);
        return found ?? candidates[0];
    }

}
}

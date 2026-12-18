using System;
using System.IO;
using System.Management.Automation;
using System.Management.Automation.Runspaces;
using System.Reflection;

class Guard {
    static int Main(string[] args) {
        try {
            if (Console.IsOutputRedirected) Console.OutputEncoding = new System.Text.UTF8Encoding(false);
            if (args.Length % 2 != 1)
                throw new ArgumentException("ai-guard.exe enable|disable|status [-Option value ...]");
            using (var reader = new StreamReader(Assembly.GetExecutingAssembly().GetManifestResourceStream("Guard")))
            using (var runspace = RunspaceFactory.CreateRunspace())
            using (var ps = PowerShell.Create()) {
                runspace.Open();
                runspace.SessionStateProxy.SetVariable("GuardRoot", AppDomain.CurrentDomain.BaseDirectory);
                ps.Runspace = runspace;
                ps.AddScript(reader.ReadToEnd().Replace("$PSScriptRoot", "$GuardRoot"))
                    .AddParameter("Action", args[0]);
                for (int i = 1; i < args.Length; i += 2) {
                    string name = args[i].TrimStart('-');
                    switch (name.ToLowerInvariant()) {
                        case "uplinkalias": case "service": case "wsluplinkprefix":
                            ps.AddParameter(name, args[i+1].Split(','));
                            break;
                        case "tunnelalias": case "clientmode":
                            ps.AddParameter(name, args[i+1]);
                            break;
                        default: throw new ArgumentException("Unknown option " + args[i]);
                    }
                }
                foreach (var item in ps.Invoke()) Console.WriteLine(item);
                foreach (var err in ps.Streams.Error) Console.Error.WriteLine(err);
                if (ps.HadErrors) return 1;
                return (int)(runspace.SessionStateProxy.GetVariable("GuardExit") ?? 0);
            }
        } catch (Exception ex) {
            Console.Error.WriteLine(ex.Message);
            return 1;
        }
    }
}

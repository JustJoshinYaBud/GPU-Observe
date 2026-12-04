// gputaskman-gui sensor host
//
// Reads GPU sensors through LibreHardwareMonitorLib (NVAPI for NVIDIA, ADL for
// AMD, IGCL for Intel). User-mode only: no kernel driver, no admin rights.
// Prints one JSON line per sample on stdout:
//
//   DATA {"time":<unix ms>,"gpus":[{"name":"...","prefix":"/gpu-nvidia/0",
//          "sensors":[{"id":"...","name":"...","type":"Temperature","value":38.0},...]}]}
//
// LibreHardwareMonitorLib is MPL-2.0 (github.com/LibreHardwareMonitor/LibreHardwareMonitor).
// This file ships next to the binary; it is part of gputaskman-gui (GPLv3).
//
using System;
using System.Collections.Generic;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using LibreHardwareMonitor.Hardware;

/// <summary>DXGI adapters (name, vendor, VRAM, LUID) - no vendor SDK needed.</summary>
public static class GpuAdapterSource
{
    [StructLayout(LayoutKind.Sequential)]
    public struct Luid { public uint Low; public int High; }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    public struct AdapterDesc1
    {
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string Description;
        public uint VendorId;
        public uint DeviceId;
        public uint SubSysId;
        public uint Revision;
        public UIntPtr DedicatedVideoMemory;
        public UIntPtr DedicatedSystemMemory;
        public UIntPtr SharedSystemMemory;
        public Luid AdapterLuid;
        public uint Flags;
    }

    [ComImport, Guid("770aae78-f26f-4dba-a829-253c83d1b387"),
     InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IFactory1
    {
        int SetPrivateData(ref Guid name, uint size, IntPtr data);
        int SetPrivateDataInterface(ref Guid name, IntPtr unknown);
        int GetPrivateData(ref Guid name, ref uint size, IntPtr data);
        int GetParent(ref Guid riid, out IntPtr parent);
        int EnumAdapters(uint index, out IntPtr adapter);
        int MakeWindowAssociation(IntPtr window, uint flags);
        int GetWindowAssociation(out IntPtr window);
        int CreateSwapChain(IntPtr device, IntPtr desc, out IntPtr swapChain);
        int CreateSoftwareAdapter(IntPtr module, out IntPtr adapter);
        int EnumAdapters1(uint index, out IAdapter1 adapter);
        int IsCurrent();
    }

    [ComImport, Guid("29038f61-3839-4626-91fd-086879011a05"),
     InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IAdapter1
    {
        int SetPrivateData(ref Guid name, uint size, IntPtr data);
        int SetPrivateDataInterface(ref Guid name, IntPtr unknown);
        int GetPrivateData(ref Guid name, ref uint size, IntPtr data);
        int GetParent(ref Guid riid, out IntPtr parent);
        int EnumOutputs(uint index, out IntPtr output);
        int GetDesc(out AdapterDesc1 desc);
        int CheckInterfaceSupport(ref Guid riid, out long version);
        int GetDesc1(out AdapterDesc1 desc);
    }

    [DllImport("dxgi.dll")]
    private static extern int CreateDXGIFactory1(ref Guid riid, out IFactory1 factory);

    public class AdapterInfo
    {
        public string Name;
        public uint VendorId;
        public long Memory;
        public string Luid;
    }

    public static List<AdapterInfo> Adapters()
    {
        List<AdapterInfo> list = new List<AdapterInfo>();
        Guid iid = new Guid("770aae78-f26f-4dba-a829-253c83d1b387");
        IFactory1 factory = null;
        try
        {
            if (CreateDXGIFactory1(ref iid, out factory) != 0 || factory == null) return list;
        }
        catch (Exception) { return list; }

        try
        {
            for (uint index = 0; ; index++)
            {
                IAdapter1 adapter = null;
                if (factory.EnumAdapters1(index, out adapter) != 0 || adapter == null) break;
                try
                {
                    AdapterDesc1 desc;
                    if (adapter.GetDesc1(out desc) == 0 && (desc.Flags & 2) == 0)
                    {
                        AdapterInfo info = new AdapterInfo();
                        info.Name = desc.Description;
                        info.VendorId = desc.VendorId;
                        info.Memory = (long)(ulong)desc.DedicatedVideoMemory;
                        info.Luid = string.Format("0x{0:x8}", desc.AdapterLuid.Low).ToLowerInvariant();
                        list.Add(info);
                    }
                }
                finally { Marshal.ReleaseComObject(adapter); }
            }
        }
        catch (Exception) { }
        finally { Marshal.ReleaseComObject(factory); }
        return list;
    }
}

/// <summary>
/// Windows GPU counters, read through PDH by their *English* counter paths.
///
/// System.Diagnostics.PerformanceCounter resolves category/counter names through
/// the UI language - so on a non-English Windows every lookup throws and the
/// process list stays empty - and it cannot see the PerfLib v2 providers the GPU
/// counters live in. PdhAddEnglishCounterW takes the English path whatever the
/// UI language, which is what Task Manager itself uses.
/// </summary>
internal static class Pdh
{
    private const uint FMT_DOUBLE = 0x00000200;
    private const uint FMT_LARGE = 0x00000400;
    private const uint MORE_DATA = 0x800007D2;   // PDH_MORE_DATA
    private const uint DETAIL_WIZARD = 400;

    [StructLayout(LayoutKind.Explicit)]
    private struct FmtValue
    {
        [FieldOffset(0)] public uint Status;
        [FieldOffset(8)] public double Double;
        [FieldOffset(8)] public long Large;
    }

    [DllImport("pdh.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern uint PdhOpenQueryW(string source, IntPtr userData, out IntPtr query);

    [DllImport("pdh.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern uint PdhAddEnglishCounterW(IntPtr query, string path, IntPtr userData,
                                                     out IntPtr counter);

    [DllImport("pdh.dll", ExactSpelling = true)]
    private static extern uint PdhCollectQueryData(IntPtr query);

    [DllImport("pdh.dll", ExactSpelling = true)]
    private static extern uint PdhGetFormattedCounterValue(IntPtr counter, uint format,
                                                           out uint type, out FmtValue value);

    [DllImport("pdh.dll", ExactSpelling = true)]
    private static extern uint PdhRemoveCounter(IntPtr counter);

    [DllImport("pdh.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern uint PdhEnumObjectItemsW(string source, string machine, string objectName,
                                                   IntPtr counters, ref uint counterLength,
                                                   IntPtr instances, ref uint instanceLength,
                                                   uint detail, uint flags);

    private static readonly Dictionary<string, IntPtr> Handles = new Dictionary<string, IntPtr>();
    private static IntPtr query = IntPtr.Zero;
    private static int lastCollect = Environment.TickCount - 1000;

    private static bool Ready()
    {
        if (query != IntPtr.Zero) return true;
        IntPtr opened;
        if (PdhOpenQueryW(null, IntPtr.Zero, out opened) != 0) return false;
        query = opened;
        return true;
    }

    /// <summary>Cached counter handle for an English path, or IntPtr.Zero.</summary>
    public static IntPtr Counter(string englishPath)
    {
        IntPtr cached;
        if (Handles.TryGetValue(englishPath, out cached)) return cached;
        if (!Ready()) return IntPtr.Zero;
        if (Handles.Count > 4000)          // engine instances churn: drop stale handles
        {
            foreach (IntPtr handle in Handles.Values)
                if (handle != IntPtr.Zero) PdhRemoveCounter(handle);
            Handles.Clear();
        }
        IntPtr added;
        if (PdhAddEnglishCounterW(query, englishPath, IntPtr.Zero, out added) != 0) added = IntPtr.Zero;
        Handles[englishPath] = added;
        return added;
    }

    /// <summary>Collects every counter in the query, at most every 200 ms.</summary>
    public static void Collect()
    {
        int now = Environment.TickCount;
        if (unchecked(now - lastCollect) < 200) return;
        if (!Ready()) return;
        if (PdhCollectQueryData(query) == 0) lastCollect = now;
    }

    public static double Double(IntPtr counter)
    {
        if (counter == IntPtr.Zero) return 0.0;
        uint type;
        FmtValue value;
        if (PdhGetFormattedCounterValue(counter, FMT_DOUBLE, out type, out value) != 0) return 0.0;
        return value.Status == 0 ? value.Double : 0.0;
    }

    public static long Large(IntPtr counter)
    {
        if (counter == IntPtr.Zero) return 0;
        uint type;
        FmtValue value;
        if (PdhGetFormattedCounterValue(counter, FMT_LARGE, out type, out value) != 0) return 0;
        return value.Status == 0 ? value.Large : 0;
    }

    private static readonly Dictionary<string, HashSet<string>> CounterNames =
        new Dictionary<string, HashSet<string>>();

    /// <summary>Counter names a counter object publishes, or null if it is not there.</summary>
    public static HashSet<string> Counters(string englishObject)
    {
        HashSet<string> cached;
        if (CounterNames.TryGetValue(englishObject, out cached)) return cached;
        HashSet<string> names = null;
        uint counterLen = 0;
        uint instanceLen = 0;
        uint status = PdhEnumObjectItemsW(null, null, englishObject, IntPtr.Zero, ref counterLen,
                                          IntPtr.Zero, ref instanceLen, DETAIL_WIZARD, 0);
        if (status == MORE_DATA && counterLen > 0)
        {
            IntPtr counterBuf = Marshal.AllocHGlobal((int)Math.Max(counterLen, 1) * 2);
            IntPtr instanceBuf = Marshal.AllocHGlobal((int)Math.Max(instanceLen, 1) * 2);
            try
            {
                status = PdhEnumObjectItemsW(null, null, englishObject, counterBuf, ref counterLen,
                                             instanceBuf, ref instanceLen, DETAIL_WIZARD, 0);
                if (status == 0)
                {
                    names = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    long at = counterBuf.ToInt64();
                    while (true)
                    {
                        string name = Marshal.PtrToStringUni(new IntPtr(at));
                        if (name == null || name.Length == 0) break;
                        names.Add(name);
                        at += (name.Length + 1) * 2;
                    }
                }
            }
            catch (Exception) { }
            finally
            {
                Marshal.FreeHGlobal(counterBuf);
                Marshal.FreeHGlobal(instanceBuf);
            }
        }
        if (names == null) return null;      // do not cache: a driver can appear later
        CounterNames[englishObject] = names;
        return names;
    }

    /// <summary>Does this build of Windows publish that counter on that object?</summary>
    public static bool HasCounter(string englishObject, string counter)
    {
        HashSet<string> names = Counters(englishObject);
        return names != null && names.Contains(counter);
    }

    /// <summary>Instance names of a counter object, addressed by its English name.</summary>
    public static List<string> Instances(string englishObject)
    {
        List<string> names = new List<string>();
        uint counterLen = 0;
        uint instanceLen = 0;
        uint status = PdhEnumObjectItemsW(null, null, englishObject, IntPtr.Zero, ref counterLen,
                                          IntPtr.Zero, ref instanceLen, DETAIL_WIZARD, 0);
        if (status != MORE_DATA || instanceLen == 0) return names;

        IntPtr counterBuf = Marshal.AllocHGlobal((int)Math.Max(counterLen, 1) * 2);
        IntPtr instanceBuf = Marshal.AllocHGlobal((int)instanceLen * 2);
        try
        {
            status = PdhEnumObjectItemsW(null, null, englishObject, counterBuf, ref counterLen,
                                         instanceBuf, ref instanceLen, DETAIL_WIZARD, 0);
            if (status != 0) return names;
            long at = instanceBuf.ToInt64();
            while (true)
            {
                string name = Marshal.PtrToStringUni(new IntPtr(at));
                if (name == null || name.Length == 0) break;
                names.Add(name);
                at += (name.Length + 1) * 2;
            }
        }
        catch (Exception) { }
        finally
        {
            Marshal.FreeHGlobal(counterBuf);
            Marshal.FreeHGlobal(instanceBuf);
        }
        return names;
    }
}

/// <summary>Per-process GPU memory and utilisation from the Windows GPU counters.</summary>
public static class GpuCounterSource
{
    // "Dedicated Usage" counts bytes a process has *committed*, not bytes that
    // are resident in VRAM. Microsoft documents the counter drifting up on its
    // own (KB4490156: "GPU process memory counters report incorrect values") and
    // warns that Task Manager's Details pane shows the same figure. On AMD's
    // WDDM provider it is not a rounding error: an idle 16 GB RX 7800 XT
    // reported 22.7 GB for AMDRSServ (a 130 MB process) and 30 GB summed over
    // all processes against 2.9 GB the card itself reports in use.
    //
    // Windows 10 1903+ publishes "Local Usage" / "Non Local Usage" - the same
    // two facts counted where the memory actually lives. Their sums match the
    // adapter's own counters (2.4 GB / 0.64 GB on that card, both within the
    // driver's own overhead). Prefer them; fall back on older builds, where the
    // committed pair is the only per-process reading there is.
    private static int _resident = -1;

    public static bool ResidentCounters()
    {
        if (_resident < 0)
        {
            _resident = (Pdh.HasCounter("GPU Process Memory", "Local Usage")
                         && Pdh.HasCounter("GPU Process Memory", "Non Local Usage")) ? 1 : 0;
        }
        return _resident == 1;
    }

    /// <summary>Which pair of counters "dedicated"/"shared" are read from.</summary>
    public static string MemorySource
    {
        get { return ResidentCounters() ? "local" : "committed"; }
    }

    public class ProcRow
    {
        public int Pid;
        public long Dedicated;
        public long Shared;
        public double GpuPct;
    }

    public static string LuidOf(string instance)
    {
        // handled shapes:
        //   pid_1234_luid_0x00000000_0x00012c33_phys_0
        //   luid_0x00000000_0x00012c33_phys_0
        int at = instance.IndexOf("luid_", StringComparison.OrdinalIgnoreCase);
        if (at < 0) return "";
        string rest = instance.Substring(at + "luid_".Length);
        string[] parts = rest.Split('_');
        return parts.Length >= 2 ? parts[1].ToLowerInvariant() : "";
    }

    public static int PidOf(string instance)
    {
        if (!instance.StartsWith("pid_", StringComparison.OrdinalIgnoreCase)) return -1;
        string rest = instance.Substring(4);
        int cut = rest.IndexOf('_');
        int pid;
        if (cut < 0 || !int.TryParse(rest.Substring(0, cut), out pid)) return -1;
        return pid;
    }

    public static Dictionary<string, Dictionary<int, ProcRow>> Snapshot()
    {
        Dictionary<string, Dictionary<int, ProcRow>> data =
            new Dictionary<string, Dictionary<int, ProcRow>>();
        Pdh.Collect();
        string dedicatedCounter = ResidentCounters() ? "Local Usage" : "Dedicated Usage";
        string sharedCounter = ResidentCounters() ? "Non Local Usage" : "Shared Usage";

        List<string> instances = Pdh.Instances("GPU Process Memory");
        for (int i = 0; i < instances.Count; i++)
        {
            string instance = instances[i];
            int pid = PidOf(instance);
            string luid = LuidOf(instance);
            if (pid <= 0 || luid.Length == 0) continue;
            ProcRow row = Row(data, luid, pid);
            row.Dedicated += Pdh.Large(Pdh.Counter(
                "\\GPU Process Memory(" + instance + ")\\" + dedicatedCounter));
            row.Shared += Pdh.Large(Pdh.Counter(
                "\\GPU Process Memory(" + instance + ")\\" + sharedCounter));
        }

        instances = Pdh.Instances("GPU Engine");
        for (int i = 0; i < instances.Count; i++)
        {
            string instance = instances[i];
            if (instance.IndexOf("engtype_", StringComparison.OrdinalIgnoreCase) < 0) continue;
            int pid = PidOf(instance);
            string luid = LuidOf(instance);
            if (pid <= 0 || luid.Length == 0) continue;
            double pct = Pdh.Double(Pdh.Counter(
                "\\GPU Engine(" + instance + ")\\Utilization Percentage"));
            ProcRow row = Row(data, luid, pid);
            if (pct > row.GpuPct) row.GpuPct = pct;   // Task Manager semantics: busiest engine
        }
        return data;
    }

    public static Dictionary<string, long> AdapterMemory()
    {
        Dictionary<string, long> totals = new Dictionary<string, long>();
        Pdh.Collect();
        List<string> instances = Pdh.Instances("GPU Adapter Memory");
        for (int i = 0; i < instances.Count; i++)
        {
            string luid = LuidOf(instances[i]);
            if (luid.Length == 0) continue;
            long value = Pdh.Large(Pdh.Counter(
                "\\GPU Adapter Memory(" + instances[i] + ")\\Dedicated Usage"));
            long existing;
            if (!totals.TryGetValue(luid, out existing) || value > existing) totals[luid] = value;
        }
        return totals;
    }

    // Adapter-level shared (system-backed) usage. The paging estimate reads the
    // delta of this between samples: pages that move between VRAM and system
    // RAM have to move this number. Dedicated Usage would not do - allocations
    // and frees change it without any transfer.
    public static Dictionary<string, long> AdapterSharedMemory()
    {
        Dictionary<string, long> totals = new Dictionary<string, long>();
        Pdh.Collect();
        List<string> instances = Pdh.Instances("GPU Adapter Memory");
        for (int i = 0; i < instances.Count; i++)
        {
            string luid = LuidOf(instances[i]);
            if (luid.Length == 0) continue;
            long value = Pdh.Large(Pdh.Counter(
                "\\GPU Adapter Memory(" + instances[i] + ")\\Shared Usage"));
            long existing;
            if (!totals.TryGetValue(luid, out existing) || value > existing) totals[luid] = value;
        }
        return totals;
    }

    private static ProcRow Row(Dictionary<string, Dictionary<int, ProcRow>> data, string luid, int pid)
    {
        Dictionary<int, ProcRow> byPid;
        if (!data.TryGetValue(luid, out byPid))
        {
            byPid = new Dictionary<int, ProcRow>();
            data[luid] = byPid;
        }
        ProcRow row;
        if (!byPid.TryGetValue(pid, out row))
        {
            row = new ProcRow();
            row.Pid = pid;
            byPid[pid] = row;
        }
        return row;
    }
}

/// <summary>Keeps adapters + per-process counters fresh off the sensor thread.</summary>
public static class GpuWatcher
{
    private static readonly object Gate = new object();
    private static List<GpuAdapterSource.AdapterInfo> _adapters = new List<GpuAdapterSource.AdapterInfo>();
    private static Dictionary<string, Dictionary<int, GpuCounterSource.ProcRow>> _processes =
        new Dictionary<string, Dictionary<int, GpuCounterSource.ProcRow>>();
    private static Dictionary<string, long> _adapterMemory = new Dictionary<string, long>();
    private static Dictionary<string, long> _adapterShared = new Dictionary<string, long>();
    private static bool _started;

    public static void Start()
    {
        if (_started) return;
        _started = true;
        System.Threading.Thread thread = new System.Threading.Thread(new System.Threading.ThreadStart(Loop));
        thread.IsBackground = true;
        thread.Start();
    }

    public static void Snapshot(out List<GpuAdapterSource.AdapterInfo> adapters,
                                out Dictionary<string, Dictionary<int, GpuCounterSource.ProcRow>> processes,
                                out Dictionary<string, long> adapterMemory,
                                out Dictionary<string, long> adapterShared)
    {
        lock (Gate)
        {
            adapters = _adapters;
            processes = _processes;
            adapterMemory = _adapterMemory;
            adapterShared = _adapterShared;
        }
    }

    private static void Loop()
    {
        long adapterStamp = 0;
        while (true)
        {
            // Adapter-level counters are cheap (a handful of instances) and the
            // per-process enumeration is not (hundreds on a cold session, tens
            // of seconds the first time). Publish the card totals on their own
            // pass so the UI can show the card's usage while the per-process
            // attribution is still being collected - an all-or-nothing snapshot
            // left the map blank for that whole warm-up.
            try
            {
                Dictionary<string, long> memory = GpuCounterSource.AdapterMemory();
                Dictionary<string, long> shared = GpuCounterSource.AdapterSharedMemory();
                lock (Gate)
                {
                    _adapterMemory = memory;
                    _adapterShared = shared;
                }
            }
            catch (Exception) { }

            try
            {
                Dictionary<string, Dictionary<int, GpuCounterSource.ProcRow>> processes =
                    GpuCounterSource.Snapshot();
                lock (Gate) { _processes = processes; }
            }
            catch (Exception) { }

            try
            {
                long now = Environment.TickCount;
                if (adapterStamp == 0 || now - adapterStamp > 10000)
                {
                    List<GpuAdapterSource.AdapterInfo> adapters = GpuAdapterSource.Adapters();
                    if (adapters.Count > 0)
                    {
                        lock (Gate) { _adapters = adapters; }
                        adapterStamp = now;
                    }
                }
            }
            catch (Exception) { }
            System.Threading.Thread.Sleep(500);
        }
    }
}

public class UpdateVisitor : IVisitor
{
    public void VisitComputer(IComputer computer) { computer.Traverse(this); }

    public void VisitHardware(IHardware hardware)
    {
        hardware.Update();
        foreach (IHardware sub in hardware.SubHardware) sub.Accept(this);
    }

    public void VisitSensor(ISensor sensor) { }

    public void VisitParameter(IParameter parameter) { }
}

static class SensorHost
{
    static string Esc(string s)
    {
        if (s == null) return "";
        StringBuilder b = new StringBuilder(s.Length + 8);
        foreach (char c in s)
        {
            if (c == '\\' || c == '"') { b.Append('\\'); b.Append(c); }
            else if (c < 32) b.Append(' ');
            else b.Append(c);
        }
        return b.ToString();
    }

    static string Num(float? value)
    {
        if (!value.HasValue) return "null";
        return value.Value.ToString("R", CultureInfo.InvariantCulture);
    }

    static void Main(string[] args)
    {
        int interval = 1000;
        if (args.Length > 0) int.TryParse(args[0], out interval);
        if (interval < 100) interval = 100;

        Computer computer = new Computer
        {
            IsGpuEnabled = true,
            IsCpuEnabled = false,
            IsMemoryEnabled = false,
            IsMotherboardEnabled = false,
            IsControllerEnabled = false,
            IsNetworkEnabled = false,
            IsStorageEnabled = false,
            IsPsuEnabled = false,
            IsPowerMonitorEnabled = false
        };

        try
        {
            computer.Open();
        }
        catch (Exception e)
        {
            Console.Out.WriteLine("DATA {\"error\":\"open failed: " + Esc(e.Message) + "\"}");
            Console.Out.Flush();
            return;
        }

        UpdateVisitor visitor = new UpdateVisitor();

        GpuWatcher.Start();

        while (true)
        {
            try
            {
                computer.Accept(visitor);
            }
            catch (Exception)
            {
                // a failing subsystem must not stop the stream
            }

            List<GpuAdapterSource.AdapterInfo> adapters;
            Dictionary<string, Dictionary<int, GpuCounterSource.ProcRow>> processes;
            Dictionary<string, long> adapterMemory;
            Dictionary<string, long> adapterShared;
            GpuWatcher.Snapshot(out adapters, out processes, out adapterMemory,
                                out adapterShared);

            StringBuilder sb = new StringBuilder(4096);
            sb.Append("DATA {\"time\":");
            sb.Append(DateTimeOffset.UtcNow.ToUnixTimeMilliseconds().ToString(CultureInfo.InvariantCulture));
            sb.Append(",\"gpus\":[");

            bool firstGpu = true;
            foreach (IHardware hardware in computer.Hardware)
            {
                string id = hardware.Identifier == null ? "" : hardware.Identifier.ToString();
                if (!id.StartsWith("/gpu")) continue;

                if (!firstGpu) sb.Append(",");
                firstGpu = false;

                sb.Append("{\"name\":\"").Append(Esc(hardware.Name));
                sb.Append("\",\"prefix\":\"").Append(Esc(id));
                sb.Append("\",\"sensors\":[");

                bool first = true;
                foreach (ISensor sensor in hardware.Sensors)
                {
                    if (!first) sb.Append(",");
                    first = false;
                    sb.Append("{\"id\":\"").Append(Esc(sensor.Identifier == null ? "" : sensor.Identifier.ToString()));
                    sb.Append("\",\"name\":\"").Append(Esc(sensor.Name ?? ""));
                    sb.Append("\",\"type\":\"").Append(Esc(sensor.SensorType.ToString()));
                    sb.Append("\",\"value\":").Append(Num(sensor.Value));
                    sb.Append("}");
                }
                sb.Append("]}");
            }
            sb.Append("]");

            sb.Append(",\"adapters\":[");
            for (int i = 0; i < adapters.Count; i++)
            {
                if (i > 0) sb.Append(",");
                GpuAdapterSource.AdapterInfo adapter = adapters[i];
                sb.Append("{\"index\":").Append(i);
                sb.Append(",\"name\":\"").Append(Esc(adapter.Name)).Append("\"");
                sb.Append(",\"vendor_id\":").Append(adapter.VendorId);
                sb.Append(",\"vram\":").Append(adapter.Memory);
                sb.Append(",\"luid\":\"").Append(adapter.Luid).Append("\"}");
            }

            sb.Append("],\"adapter_memory\":{");
            bool firstMemory = true;
            foreach (KeyValuePair<string, long> pair in adapterMemory)
            {
                if (!firstMemory) sb.Append(",");
                firstMemory = false;
                sb.Append("\"").Append(pair.Key).Append("\":").Append(pair.Value);
            }

            sb.Append("},\"adapter_shared\":{");
            bool firstShared = true;
            foreach (KeyValuePair<string, long> pair in adapterShared)
            {
                if (!firstShared) sb.Append(",");
                firstShared = false;
                sb.Append("\"").Append(pair.Key).Append("\":").Append(pair.Value);
            }

            sb.Append("},\"proc_memory_source\":\"")
              .Append(GpuCounterSource.MemorySource).Append("\"");

            sb.Append(",\"processes\":{");
            bool firstLuid = true;
            foreach (KeyValuePair<string, Dictionary<int, GpuCounterSource.ProcRow>> luidPair in processes)
            {
                if (!firstLuid) sb.Append(",");
                firstLuid = false;
                sb.Append("\"").Append(luidPair.Key).Append("\":[");
                bool firstProcess = true;
                foreach (KeyValuePair<int, GpuCounterSource.ProcRow> rowPair in luidPair.Value)
                {
                    if (!firstProcess) sb.Append(",");
                    firstProcess = false;
                    GpuCounterSource.ProcRow row = rowPair.Value;
                    sb.Append("{\"pid\":").Append(row.Pid);
                    sb.Append(",\"dedicated\":").Append(row.Dedicated);
                    sb.Append(",\"shared\":").Append(row.Shared);
                    sb.Append(",\"gpu_pct\":").Append(
                        row.GpuPct.ToString("0.###", CultureInfo.InvariantCulture));
                    sb.Append("}");
                }
                sb.Append("]");
            }
            sb.Append("}}");

            Console.Out.WriteLine(sb.ToString());
            Console.Out.Flush();
            Thread.Sleep(interval);
        }
    }
}
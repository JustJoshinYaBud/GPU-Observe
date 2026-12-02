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
using System.Diagnostics;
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

/// <summary>Per-process GPU memory and utilisation from the Windows GPU counters.</summary>
public static class GpuCounterSource
{
    private static readonly Dictionary<string, PerformanceCounter> Counters =
        new Dictionary<string, PerformanceCounter>();

    public class ProcRow
    {
        public int Pid;
        public long Dedicated;
        public long Shared;
        public double GpuPct;
    }

    private static PerformanceCounter Counter(string category, string counter, string instance)
    {
        string key = category + "|" + counter + "|" + instance;
        PerformanceCounter cached;
        if (Counters.TryGetValue(key, out cached)) return cached;
        PerformanceCounter created = null;
        try { created = new PerformanceCounter(category, counter, instance, true); }
        catch (Exception) { }
        Counters[key] = created;
        return created;
    }

    private static double Read(PerformanceCounter counter)
    {
        if (counter == null) return 0.0;
        try { return counter.NextValue(); }
        catch (Exception) { return 0.0; }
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
        try
        {
            PerformanceCounterCategory category = new PerformanceCounterCategory("GPU Process Memory");
            foreach (string instance in category.GetInstanceNames())
            {
                int pid = PidOf(instance);
                string luid = LuidOf(instance);
                if (pid <= 0 || luid.Length == 0) continue;
                ProcRow row = Row(data, luid, pid);
                row.Dedicated += (long)Read(Counter("GPU Process Memory", "Dedicated Usage", instance));
                row.Shared += (long)Read(Counter("GPU Process Memory", "Shared Usage", instance));
            }
        }
        catch (Exception) { }

        try
        {
            PerformanceCounterCategory engines = new PerformanceCounterCategory("GPU Engine");
            foreach (string instance in engines.GetInstanceNames())
            {
                if (instance.IndexOf("engtype_", StringComparison.OrdinalIgnoreCase) < 0) continue;
                int pid = PidOf(instance);
                string luid = LuidOf(instance);
                if (pid <= 0 || luid.Length == 0) continue;
                double pct = Read(Counter("GPU Engine", "Utilization Percentage", instance));
                ProcRow row = Row(data, luid, pid);
                if (pct > row.GpuPct) row.GpuPct = pct;   // Task Manager semantics: busiest engine
            }
        }
        catch (Exception) { }
        return data;
    }

    public static Dictionary<string, long> AdapterMemory()
    {
        Dictionary<string, long> totals = new Dictionary<string, long>();
        try
        {
            PerformanceCounterCategory category = new PerformanceCounterCategory("GPU Adapter Memory");
            foreach (string instance in category.GetInstanceNames())
            {
                string luid = LuidOf(instance);
                if (luid.Length == 0) continue;
                long value = (long)Read(Counter("GPU Adapter Memory", "Dedicated Usage", instance));
                long existing;
                if (!totals.TryGetValue(luid, out existing) || value > existing) totals[luid] = value;
            }
        }
        catch (Exception) { }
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
                                out Dictionary<string, long> adapterMemory)
    {
        lock (Gate)
        {
            adapters = _adapters;
            processes = _processes;
            adapterMemory = _adapterMemory;
        }
    }

    private static void Loop()
    {
        long adapterStamp = 0;
        while (true)
        {
            try
            {
                Dictionary<string, Dictionary<int, GpuCounterSource.ProcRow>> processes =
                    GpuCounterSource.Snapshot();
                Dictionary<string, long> memory = GpuCounterSource.AdapterMemory();
                lock (Gate)
                {
                    _processes = processes;
                    _adapterMemory = memory;
                }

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
            GpuWatcher.Snapshot(out adapters, out processes, out adapterMemory);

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

            sb.Append("},\"processes\":{");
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
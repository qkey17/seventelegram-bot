"""Summarize timestamped Oracle process-group counters without user data."""
import argparse
import json
from pathlib import Path


def counters(value, key):
    return {row.split()[0]:int(row.split()[1]) for row in value.get(key,"").splitlines() if len(row.split())==2}


def summarize(records, start, end):
    selection=[row for row in records if start <= row["timestamp"] <= end and row["app"] and row["tunnel"]]
    if len(selection)<2:
        raise ValueError("Missing sample window")
    def mib(number):
        return round(number/1024**2,3)
    def group(name):
        values=[row[name] for row in selection]
        last,first=values[-1],values[0]
        begin,end=(counters(row,"cpu.stat") for row in (first,last))
        delta={event:value-counters(first,"memory.events").get(event,0)
               for event,value in counters(last,"memory.events").items()}
        if any(value<0 for value in delta.values()) or end["usage_usec"]<begin["usage_usec"]:
            raise ValueError("A restart separated samples; split the time windows")
        def io_total(row,metric):
            return sum(int(field.split("=",1)[1]) for line in row.get("io.stat","").splitlines()
                       for field in line.split()[1:] if field.startswith(metric+"="))
        pressure=lambda row:[int(line.rsplit("total=",1)[1]) for line in row.get("memory.pressure","").splitlines()]
        final_pressure,initial_pressure=pressure(last),pressure(first)
        return {"peak_mib":mib(max(int(row["memory.peak"]) for row in values)),
                "max_sampled_mib":mib(max(int(row["memory.current"]) for row in values)),
                "cpu_seconds":round((end["usage_usec"]-begin["usage_usec"])/1_000_000,3),
                "cpu_percent_of_core":round((end["usage_usec"]-begin["usage_usec"]) /
                    (selection[-1]["timestamp"]-selection[0]["timestamp"])/10_000,3),
                "pids_max":max(int(row["pids.current"]) for row in values),
                "events_delta":delta,"events_at_end":counters(last,"memory.events"),
                "io_read_bytes_delta":io_total(last,"rbytes")-io_total(first,"rbytes"),
                "io_write_bytes_delta":io_total(last,"wbytes")-io_total(first,"wbytes"),
                "memory_psi_us_delta":[end-begin for end,begin in zip(final_pressure,initial_pressure,strict=True)]}
    return {"samples":len(selection),"duration_s":round(selection[-1]["timestamp"]-selection[0]["timestamp"],2),
            "app":group("app"),"tunnel":group("tunnel"),
            "minimum_host_available_mib":round(min(row["host_mem_available_kib"] for row in selection)/1024,3),
            "combined_sampled_mib":mib(max(int(row["app"]["memory.current"])+int(row["tunnel"]["memory.current"])
                                           for row in selection)),
            "disk_peak_mib":mib(max(row["data_filesystem_bytes"][1] for row in selection)),
            "filesystem_usable_mib":mib(selection[-1]["data_filesystem_bytes"][0])}


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("capture",type=Path)
    parser.add_argument("start",type=float)
    parser.add_argument("end",type=float)
    args=parser.parse_args()
    rows=[]
    for line in args.capture.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    print(json.dumps(summarize(rows,args.start,args.end),indent=2,sort_keys=True))

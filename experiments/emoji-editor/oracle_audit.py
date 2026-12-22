"""Read only counters and the completed synthetic publication in the Oracle preview."""
from pathlib import Path
import json
import sqlite3
from subprocess import check_output

UNIT = "7tg-editor-preview.service"
DATA = Path("/var/lib/7tg-editor-preview")
ROOT = Path("/opt/7tg-editor-preview")
PRODUCTION = ["7tg.service","tdb.service","tdb-local-bot-api.service"]
DRAFT = "b37ae711-4101-40f4-9bd0-e5493118f5c8"


def read(*args):
    return check_output(args,text=True).strip()


def unit(name, fields):
    out=read("systemctl","show",name,*("-p"+field for field in fields))
    return dict(line.split("=",1) for line in out.splitlines())


def main():
    result={}
    properties=("ActiveState","SubState","NRestarts","ActiveEnterTimestampMonotonic")
    result["production"]={name:unit(name,properties) for name in PRODUCTION}
    result["production_release"]=Path("/opt/7tg/app/current").resolve().name
    result["preview"]=unit(UNIT,properties+("MainPID","MemoryHigh","MemoryMax","MemorySwapMax","CPUQuotaPerSecUSec",
                                          "CPUWeight","TasksMax","LimitNOFILE","ControlGroup"))
    pid=result["preview"].pop("MainPID")
    slots=("/run/tcd-7tg/resource.lock","/run/tcd-7tg/tcd-demand.lock")
    host=read("stat","-c","%d:%i %a",*slots).splitlines()
    inside=read("nsenter","-t",pid,"-m","--","stat","-c","%d:%i %a",*slots).splitlines()
    assert host==inside
    result["lock_identity"]={"resource":host[0],"demand":host[1],"matches_preview_namespace":True}
    result["candidate"]=ROOT.joinpath("current").resolve().name
    result["previous"]=ROOT.joinpath("previous").resolve().name
    result["workspace_used_bytes"]=int(read("du","-sB1",str(DATA)).split()[0])
    result["workspace_image_bytes"]=ROOT.joinpath("work.ext4").stat().st_size
    result["proxy"]=unit("7tg-editor-preview-proxy.service",("ActiveState","MemoryCurrent","MemoryPeak","MemoryMax"))
    cgroup=Path("/sys/fs/cgroup"+result["preview"]["ControlGroup"])
    held=0
    for process in (cgroup/"cgroup.procs").read_text().split():
        try:
            descriptors=list(Path("/proc",process,"fd").iterdir())
        except FileNotFoundError:
            continue
        for descriptor in descriptors:
            try:
                held+=str(descriptor.readlink()) in slots
            except FileNotFoundError:
                pass
    result["open_preview_slot_descriptors"]=held
    with sqlite3.connect("file:" + (DATA/"state/editor.sqlite3").as_posix() + "?mode=ro",uri=True) as db:
        row=db.execute("SELECT id,status,total,reserved,updated FROM publications WHERE draft=?",(DRAFT,)).fetchone()
        assert row is not None
        job,status,count,reserved,updated=row
        finalized,remaining,attempts,peak_attempts=db.execute("""SELECT count(custom_id),count(data),sum(attempts),max(attempts)
                                                              FROM prepared_items WHERE job=?""",(job,)).fetchone()
        public_parts=db.execute("SELECT count,count(*) FROM parts WHERE job=? GROUP BY count",(job,)).fetchall()
        result["publication"]={"status":status,"total":count,"verified":finalized,"pending_bytes":reserved,"media_rows_remaining":remaining,
                               "write_attempts":attempts,"max_attempts_per_item":peak_attempts,"completed_epoch":updated,
                               "parts":public_parts,"rate_wait_entered":bool(db.execute("SELECT 1 FROM publication_rate").fetchone())}
    for folder in ("tmp","queue"):
        result["clean_"+folder]=not any(path.is_file() and path.name not in {".7tg.lock",".7tg-run.json"}
                                        for path in (DATA/folder).rglob("*"))
    print(json.dumps(result,indent=2,sort_keys=True))


if __name__ == "__main__":
    main()

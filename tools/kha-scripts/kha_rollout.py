#!/usr/bin/env python3
"""Update every node whose app differs from the dist/ build in the repo, over the bus.

  python tools/kha-scripts/kha_rollout.py [--build] [--gateways] [--only XX,YY] [--go]

Without --go it only prints the plan: which nodes run which app, which differ from the local build (by app
CRC), how they would be flashed (group or address, through which bridge) and whether a build is older than
its sources.

With --go, per flash step:
  1. reads the registers (RAM copy, what the node runs with right now) of every node the step reaches
  2. flashes with kha_fw.py (which checks the app CRC of every node afterwards)
  3. reads the registers again and writes every byte that differs back (audio mode, relay states, ...)
  4. stops at the first failure
Writes the plan, the register copies and the result to logs/rollout-<time>.json, and puts a NOP marker
frame on the bus at the start and the end (EE00 + "ROLLOUT <time>" in hex), so both logs can be cut there.

Bridges: --remote (default 192.168.1.1, kha_listen on blacksheep) for everything, --local (default
127.0.0.1, kha_serial_log.py) for the gateway behind --remote, which can't be reached through itself.
Gateways are only flashed with --gateways, one after the other and each through the other bridge: first
the one behind --local (through --remote), then the one behind --remote (through --local, after the first
answered again).

--build runs make for every project whose build is older than its sources or the stack (Windows: subst to a
short drive letter, MPLAB's make, the avr toolchain on PATH). Only those: a build embeds its build time, so
a fresh build always differs from what the nodes run. Without --build, a stale build stops --go.
"""

import argparse
import datetime
import glob
import json
import os
import subprocess
import sys
import time
import zlib

from intelhex import IntelHex

from kha_backup import Bridge, TYPES, bridge_address, register_len

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
LOG_DIR = os.path.join(HERE, "logs")
KHA_FW = os.path.join(HERE, "kha_fw.py")

# board type -> project (same table as kha_updi.py)
APPS = {
  0x02: "kha-nodes/kha-led-ikea/kha-led-ikea-node/kha-led-ikea-node.X",
  0x03: "kha-nodes/kha-gateway-usb/kha-gateway-usb.X",
  0x04: "kha-nodes/kha-relay-2x3/kha-relay-2x3-node/kha-relay-2x3-node.X",
  0x05: "kha-nodes/kha-main/kha-main.X",
  0x07: "kha-nodes/kha-led-strip/kha-led-strip.X",
  0xA0: "kha-bgt-subrack/kha-bgt-audio/kha-bgt-audio.X",
  0xA1: "kha-bgt-subrack/kha-bgt-power/kha-bgt-power.X",
  0xA2: "kha-bgt-subrack/kha-bgt-dark/kha-bgt-dark.X",
  0xA3: "kha-bgt-subrack/kha-bgt-guru/kha-bgt-guru.X",
  0xA4: "kha-bgt-subrack/kha-bgt-hsi/kha-bgt-hsi.X",
  0xA5: "kha-bgt-subrack/kha-bgt-kaox/kha-bgt-kaox.X",
  0xA6: "kha-bgt-subrack/kha-bgt-main/kha-bgt-main.X",
  0xA7: "kha-bgt-subrack/kha-bgt-preset/kha-bgt-preset.X",
  0xA8: "kha-bgt-subrack/kha-bgt-rainbow/kha-bgt-rainbow.X",
}
GATEWAY = 0x03
COMMON = "kha-common.X"  # the stack, part of every app

# what the person at the bus has to do after a node of this type was flashed
AFTER = {
  0xA1: "power buttons are out of sync with their relays: press them to resync",
}

TOOLCHAIN = r"C:\Users\kiu\Documents\projects\avr8-gnu-toolchain-win32_x86_64\bin"
MAKE_DIR = r"C:\Program Files\Microchip\MPLABX\v6.20\gnuBins\GnuWin32\bin"

APP_START, APP_END = 0x4000, 0x10000
CHUNK = 0x40  # register bytes per read / write frame
SETTLE = 3  # seconds after kha_fw.py before reading the registers again
NOP_TO = "EE"  # nobody has this address, command 00 = NOP: the marker frame


def hexfile(project):
  name = os.path.basename(project)[:-2]  # "kha-bgt-audio.X" -> "kha-bgt-audio"
  return os.path.join(ROOT, project, "dist", "default", "production", name + ".X.production.hex")


def app_crc(path):
  """App CRC as the node computes it at every boot (see kha_fw.py)"""
  ih = IntelHex(path)
  return zlib.crc32(bytes(ih[a] for a in range(APP_START, APP_END))) ^ 0xFFFFFFFF


def newest_source(project):
  """(mtime, path) of the newest .c / .h of the project (without its generated version header) and the stack"""
  files = [f for d in (project, COMMON) for f in glob.glob(os.path.join(ROOT, d, "**", "*.[ch]"), recursive=True)
           if os.path.basename(f) != "kha-version.h" and os.sep + "build" + os.sep not in f
           and os.sep + "dist" + os.sep not in f]
  return max((os.path.getmtime(f), f) for f in files)


def build(projects):
  """make for every project; returns False on the first failure"""
  # long paths break the include resolution: build on a short drive letter (an existing subst of ROOT is reused)
  drive = None
  for line in subprocess.run(["subst"], capture_output=True, text=True).stdout.splitlines():
    if line.rstrip().lower().endswith(ROOT.lower()):
      drive = line[0]
  if drive is None:
    drive = next(d for d in "KLMNOPQRSTUVWXYZ" if not os.path.exists(d + ":\\"))
    subprocess.run(["subst", drive + ":", ROOT], check=True)
  env = dict(os.environ, PATH=TOOLCHAIN + os.pathsep + MAKE_DIR + os.pathsep + os.environ["PATH"])
  for project in projects:
    cwd = os.path.join(drive + ":\\", project.replace("/", "\\"))
    r = subprocess.run([os.path.join(MAKE_DIR, "make.exe"), "-f", "nbproject/Makefile-default.mk", "CONF=default",
                        "build"], cwd=cwd, env=env, capture_output=True, text=True)
    errors = [l for l in (r.stdout + r.stderr).splitlines() if " error:" in l or "undefined reference" in l]
    print("  build {:52} {}".format(project, "ok" if r.returncode == 0 else "FAILED"))
    for l in errors[:5]:
      print("    " + l)
    if r.returncode != 0:
      return False
  return True


def idents(bridge, to="FF", wait=4):
  """{addr: 20-byte ident payload} of the replies to <to>E0"""
  since = time.time()
  bridge.send(to + "E0")
  time.sleep(wait)
  with bridge.lock:
    return {f: p for t, f, _, c, p in bridge.seen if t >= since and c == 0xE1 and len(p) == 20}


def ident_one(bridge, addr, timeout=3):
  since = time.time()
  bridge.send("{:02X}E0".format(addr))
  p = bridge.wait(since, 0xE1, addr, lambda p: len(p) == 20, timeout)
  return p


def read_registers(bridge, addr):
  n = register_len(bridge, addr)
  regs = b""
  for start in range(0, n, CHUNK):
    chunk = bridge.read(addr, start, min(CHUNK, n - start))
    if not chunk:
      raise RuntimeError("{:02X}: register read {:02X}+{:02X} failed".format(addr, start, min(CHUNK, n - start)))
    regs += chunk
  return regs


def restore(bridge, addr, before, after):
  """Write the bytes of <before> that differ in <after> back (D6, contiguous runs); returns [(reg, old, new)]"""
  diffs = [i for i in range(min(len(before), len(after))) if before[i] != after[i]]
  runs, i = [], 0
  while i < len(diffs):
    j = i
    while j + 1 < len(diffs) and diffs[j + 1] == diffs[j] + 1 and diffs[j + 1] - diffs[i] < CHUNK:
      j += 1
    runs.append((diffs[i], diffs[j] + 1))
    i = j + 1
  for a, b in runs:
    bridge.send("{:02X}D6{:02X}{}".format(addr, a, before[a:b].hex().upper()))
    time.sleep(0.2)
  return [(r, after[r], before[r]) for r in diffs]


def marker(bridge, text):
  bridge.send(NOP_TO + "00" + text.encode("ascii").hex().upper())


def plan_steps(nodes, outdated, args, gateway_of):
  """Flash steps [(target, type, rev, [addrs], bridge name)]: a group when every node of that type / rev in
  the group needs the update and nothing else of that type / rev is in it, else per address. Gateways last,
  each by address through the other bridge (the one behind --local first)."""
  steps, done = [], set()
  for addr in sorted(outdated):
    if addr in done or nodes[addr]["type"] == GATEWAY:
      continue
    n = nodes[addr]
    same = [a for a, m in nodes.items() if m["type"] == n["type"] and m["rev"] == n["rev"]]
    group = n["group"]
    in_group = [a for a in same if nodes[a]["group"] == group]
    if 0xF1 <= group <= 0xFE and len(in_group) > 1 and all(a in outdated for a in in_group):
      targets, target = sorted(in_group), "{:02X}".format(group)
    else:
      targets, target = [addr], "{:02X}".format(addr)
    done.update(targets)
    steps.append((target, n["type"], n["rev"], targets, "remote"))
  gateways = [a for a in outdated if nodes[a]["type"] == GATEWAY]
  order = sorted(gateways, key=lambda a: a != gateway_of.get("local"))  # the one behind --local first
  for a in order:
    via = "local" if a == gateway_of.get("remote") else "remote"
    steps.append(("{:02X}".format(a), GATEWAY, nodes[a]["rev"], [a], via))
  return steps


def main():
  parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  parser.add_argument("--remote", default="192.168.1.1", help="main bridge HOST[:PORT] (kha_listen)")
  parser.add_argument("--local", default="127.0.0.1", help="second bridge HOST[:PORT] (kha_serial_log.py)")
  parser.add_argument("--build", action="store_true",
                      help="run make for every project whose build is older than its sources (or missing)")
  parser.add_argument("--gateways", action="store_true", help="flash outdated gateways too (cross, see above)")
  parser.add_argument("--only", help="comma-separated addresses: update only these")
  parser.add_argument("--go", action="store_true", help="flash (without it: plan only)")
  args = parser.parse_args()

  if args.build:
    # only stale builds: every build embeds its build time, so a fresh build always differs from the nodes
    todo = [p for p in sorted(set(APPS.values()))
            if not os.path.isfile(hexfile(p)) or os.path.getmtime(hexfile(p)) < newest_source(p)[0]]
    print("build: " + ("nothing older than its sources" if not todo else "{} project(s)".format(len(todo))))
    if todo and not build(todo):
      return 1

  bridges = {"remote": Bridge(bridge_address(args.remote)), "local": Bridge(bridge_address(args.local))}
  for b in bridges.values():
    b.send("")  # register as the bridge's reply target; its gateway shows up in the TX lines
  time.sleep(1)

  found = idents(bridges["remote"])
  gateway_of = {}
  for name, b in bridges.items():  # the gateway behind a bridge: from its own TX lines (a NOP nobody answers)
    b.send(NOP_TO + "00")
  time.sleep(1.5)
  for name, b in bridges.items():
    if b.gateway is not None:
      gateway_of[name] = b.gateway
  local_up = "local" in gateway_of
  print("bridges: remote {} -> gateway {}, local {} -> {}".format(
    args.remote, "%02X" % gateway_of["remote"] if "remote" in gateway_of else "?",
    args.local, "gateway %02X" % gateway_of["local"] if local_up else "no answer"))
  if "remote" not in gateway_of:
    print("the remote bridge doesn't answer")
    return 1
  own = gateway_of["remote"]  # can't answer through its own bridge: ask through the local one
  if own not in found and local_up:
    p = ident_one(bridges["local"], own)
    if p:
      found[own] = p

  nodes, outdated, stale = {}, set(), {}
  only = {int(a, 16) for a in args.only.split(",")} if args.only else None
  print("\n{:4} {:14} {:3} {:5} {:8} {:8} {:8}  {}".format("addr", "type", "rev", "group", "app", "crc", "build", ""))
  for addr in sorted(found):
    p = found[addr]
    n = {"type": p[0], "rev": p[1], "group": p[2], "app_mode": p[3] != 0, "app": p[12:16].hex().upper(),
         "crc": p[16:20].hex().upper()}
    nodes[addr] = n
    project = APPS.get(n["type"])
    note, build_crc = "", None
    if project is None:
      note = "no project for this type"
    elif not os.path.isfile(hexfile(project)):
      note = "no build"
    else:
      build_crc = "%08X" % app_crc(hexfile(project))
      src_time, src = newest_source(project)
      if os.path.getmtime(hexfile(project)) < src_time:
        stale[project] = os.path.relpath(src, ROOT)
        note = "build older than " + os.path.relpath(src, ROOT)
      if build_crc != n["crc"]:
        if only is not None and addr not in only:
          note = (note + ", " if note else "") + "differs, not in --only"
        elif n["type"] == GATEWAY and not args.gateways:
          note = (note + ", " if note else "") + "differs, gateway (--gateways)"
        elif n["type"] == GATEWAY and not local_up:
          note = (note + ", " if note else "") + "differs, gateway: needs both bridges"
        else:
          outdated.add(addr)
          note = (note + ", " if note else "") + "UPDATE"
    n["build_crc"] = build_crc
    print("{:02X}   {:14} {:02X}  {:02X}    {:8} {:8} {:8}  {}".format(
      addr, TYPES.get(n["type"], "?"), n["rev"], n["group"], n["app"], n["crc"], build_crc or "-", note))
  if not local_up:
    print("\n(local bridge not answering: gateway {} not listed)".format("%02X" % own))

  steps = plan_steps(nodes, outdated, args, gateway_of)
  print("\nplan:" if steps else "\nnothing to update")
  for target, t, rev, targets, via in steps:
    print("  {} {:02X} {:02X} -> {} through {}".format(target, t, rev, " ".join("%02X" % a for a in targets), via))
  bad = {APPS[nodes[a]["type"]] for a in outdated if APPS[nodes[a]["type"]] in stale}
  if bad:
    print("\nbuild older than its sources (run with --build):")
    for p in sorted(bad):
      print("  {}: {}".format(p, stale[p]))
  if not args.go or not steps:
    return 0
  if bad:
    print("\nstopped: stale builds")
    return 1

  # --- go ---
  stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
  os.makedirs(LOG_DIR, exist_ok=True)
  log = {"started": stamp, "nodes": {"%02X" % a: n for a, n in nodes.items()}, "steps": []}
  log_path = os.path.join(LOG_DIR, "rollout-{}.json".format(stamp))

  def save():
    with open(log_path, "w", encoding="utf-8") as f:
      json.dump(log, f, indent=1)

  def bridge_for(addr):
    """Register access: the gateway behind remote only through local"""
    return bridges["local"] if addr == own else bridges["remote"]

  marker(bridges["remote"], "ROLLOUT " + stamp)
  print("\nmarker on the bus: {}00 + 'ROLLOUT {}'".format(NOP_TO, stamp))
  failed, todo_after = False, set()
  for target, t, rev, targets, via in steps:
    print("\n=== {} ({} {}) through {}".format(target, TYPES.get(t, "?"), " ".join("%02X" % a for a in targets), via))
    if t == GATEWAY:  # the gateway that carries this flash must answer (through the other bridge) first
      carrier = gateway_of[via]
      if not ident_one(bridges["remote" if via == "local" else "local"], carrier):
        print("gateway {:02X} (the way to {}) doesn't answer: stopped".format(carrier, target))
        failed = True
        break
    step = {"target": target, "type": "%02X" % t, "nodes": {}}
    log["steps"].append(step)
    before = {}
    for a in targets:
      before[a] = read_registers(bridge_for(a), a)
      step["nodes"]["%02X" % a] = {"before": before[a].hex().upper()}
    save()
    print("flashing (kha_fw.py, ~40 s per step) ...", flush=True)
    env = dict(os.environ, KHA_GATEWAY=bridge_address(getattr(args, via))[0])
    r = subprocess.run([sys.executable, KHA_FW, target, "%02X" % t, "%02X" % rev, hexfile(APPS[t])],
                       env=env, capture_output=True, text=True)
    out = r.stdout.splitlines()
    print("\n".join(l for l in out[out.index("after:"):]) if "after:" in out else "\n".join(out[-10:]))
    step["kha_fw"] = r.returncode
    if r.returncode != 0:
      print("kha_fw.py failed: stopped")
      failed = True
      save()
      break
    time.sleep(SETTLE)
    for a in targets:
      b = bridge_for(a)
      after = read_registers(b, a)
      changed = restore(b, a, before[a], after) if after != before[a] else []
      final = read_registers(b, a) if changed else after
      entry = step["nodes"]["%02X" % a]
      entry.update(after=after.hex().upper(), restored=[["%02X" % x for x in c] for c in changed],
                   final=final.hex().upper())
      if len(after) != len(before[a]):
        print("  {:02X}: register length {} -> {}, not restored".format(a, len(before[a]), len(after)))
      if changed:
        print("  {:02X}: restored {}".format(a, ", ".join("{:02X}: {:02X} -> {:02X}".format(*c) for c in changed)))
      print("  {:02X}: registers {}".format(a, "as before" if final == before[a] else "DIFFER: " + final.hex().upper()))
      if final != before[a]:
        failed = True
    if t in AFTER:
      todo_after.add(AFTER[t])
    save()
    if failed:
      print("stopped")
      break

  marker(bridges["remote"], "ROLLOUT END " + stamp)
  log["result"] = "failed" if failed else "ok"
  save()
  print("\n{}: log {}".format("FAILED" if failed else "done", os.path.relpath(log_path, ROOT)))
  for t in sorted(todo_after):
    print("to do: " + t)
  return 1 if failed else 0


if __name__ == "__main__":
  sys.exit(main())

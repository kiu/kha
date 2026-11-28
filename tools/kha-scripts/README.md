# kha-scripts

Scripts for updating firmware via the bus

Uses [kha-gateway-usb](../../kha-nodes/kha-gateway-usb) and [kha-gateway-usb-service](../../kha-nodes/kha-gateway-usb-service)




## kha_fw.py

`kha_fw.py [--slow] <device address 01-FF> <board type> <board rev> <hex file>`, gateway from `KHA_GATEWAY`
(default 192.168.1.1, `127.0.0.1` for the local `kha_serial_log.py`).

- Before flashing it sends an ident request (FFE0 for a group or broadcast) and lists the nodes that match
  address/group, board type and rev.
- It waits for each node's bootloader UP after the reboot, then sends BOOT STAY. A matching node that missed
  the ident but sends an UP is added; a listed node without bootloader UP is reported (didn't reboot).
- After the final reboot it waits for each node's app UP and checks that it runs the app with the CRC of the
  hex file (CRC-32 over 0x4000..0xFFFF without the final XOR, as the node computes it at every boot;
  stacks before the full-CRC change stopped at 0xFFFE). Nodes whose UP got lost are asked by ident. A
  lost bootloader UP is accepted when the app CRC changed to the new one. Exit code 1 if one fails.
- TX ON (`FFF1`) goes out whatever happens after TX OFF (an error, Ctrl-C), so the other nodes don't stay
  silent until their next reboot.
- The replies come back over UDP: the bridge sends the gateway's lines to the last UDP sender for 60 s.
- Short pauses by default (~35 s for a 16-page app). `--slow` uses the original fixed pauses; they are
  also used when no node answers the ident, because the result can't be checked then.

## kha_rollout.py

`kha_rollout.py [--build] [--gateways] [--only XX,YY] [--go]`: updates every node whose app differs from
the `dist/` build in the repo. Without `--go` it only prints the plan.

- Plan: ident of all nodes (the gateway behind `--remote` through `--local`), app CRC of each node against
  the CRC of its project's hex file, and a check that no build is older than its sources or the stack.
- Steps: a group when every node of that board type and rev in the group needs the update, else by
  address. Gateways only with `--gateways`, last, each by address and through the other bridge: first the
  one behind `--local` (through `--remote`), then the one behind `--remote` (through `--local`, once the
  first answers again). Never a gateway through itself.
- Per step: reads the registers of every node it reaches (the RAM copy, what the node runs with right now),
  flashes with `kha_fw.py`, reads them again and writes every byte that differs back (audio mode, relay
  states). Stops at the first failure.
- Marks start and end on the bus with a NOP frame to EE (`EE00` + "ROLLOUT <time>" in ASCII), so both
  gateway logs can be cut there, and writes plan, register copies and results to
  `logs/rollout-<time>.json`.
- `--build` runs make for the projects whose build is older than their sources (Windows: subst to a short
  drive letter, MPLAB's make, the avr toolchain). Only those: every build embeds its build time, so a fresh
  build always differs from what the nodes run.
- Bridges: `--remote` (default 192.168.1.1, kha_listen) and `--local` (default 127.0.0.1,
  `kha_serial_log.py`). Without the local bridge everything works except the gateway behind `--remote`.

## kha_backup.py

`kha_backup.py [--local HOST[:PORT]] [--remote HOST[:PORT]] [--local-gateway XX]`: backs up every node's
registers over the bus through the local bridge (default 127.0.0.1:5005). The gateway behind it can't be
read through itself: it needs a second bridge (`--remote`, or `KHA_GATEWAY_REMOTE`), otherwise it's skipped. Finds each node's register length with single-byte reads, writes one JSON file per
node into `inventory/` and an overview into `INVENTORY.local.md` (both gitignored). What `kha_updi.py`
restores comes from the REGISTER SETUP sheet in `kha-protocol.ods` (wipe + setup commands per node); the
RAM values read over the bus are kept as `registers_ram` and differences are listed (switch states like
power buttons that are on right now). Location and UPDI data already in a JSON file are kept.

## kha_updi.py

`kha_updi.py [--firmware <dir>] [--force] [--probe] [--no-bus] [--expect <address>]`: flashes bootloader +
app onto one node via UPDI (Atmel-ICE, `pip install pymcuprog intelhex`) and restores its registers from
`inventory/<address>.json`. Use it for a new chip, a node without a working bootloader, or a node that
can't be flashed over the bus.

- Probe session first: lock state and USERROW if readable. The node reboots after every UPDI session, so
  its UP on the bus identifies it even when it's locked (`--probe` stops here).
- Chip erase (also unlocks a locked chip), then USERROW (type, rev, address, group) and the chip serial
  decide which app it gets. It only asks when something doesn't fit: unknown node, mismatch between
  probe and USERROW, inventory type differs, already flashed.
- Writes the merged flash image (bootloader + app, flash addresses only), the fuses that differ from the
  bootloader's, and the EEPROM image (registers, 0x42 marker at 0xFF), each verified.
- Lets the node boot and reads back the boot / app version and CRC it wrote into its EEPROM; the app CRC
  must match the image.
- Records serial and date in the node's JSON file and in `INVENTORY.local.md`.
- The hex files come from the `dist/` builds in the repo (board type -> project in `APPS`), or with
  `--firmware <dir>` from a directory with files of the same names (e.g. a saved set for a rollback).

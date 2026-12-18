"""Čtení výhradně lokálního soketu Nagios Livestatus uvnitř Checkmk."""
import json
import socket
import sys

PATH="/omd/sites/polarita/tmp/run/live"


def query_services(sock_path=PATH):
    """Načte stav hlavní kontroly Check_MK i všech služeb Polarita * včetně plugin_output."""
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as channel:
        channel.settimeout(7)
        channel.connect(sock_path)
        channel.sendall(
            b"GET services\n"
            b"Columns: description state state_type last_check is_flapping percent_state_change plugin_output\n"
            b"Filter: host_name = polarita-hq\n"
            b"OutputFormat: json\n\n"
        )
        channel.shutdown(socket.SHUT_WR)
        with channel.makefile("rb") as stream:
            rows=json.load(stream)
    return {
        desc: {
            "stav": state,
            "typ": kind,
            "cas": epoch,
            "kolisa": flapping,
            "zmeny_pct": percent,
            "detail": output or "",
        }
        for desc, state, kind, epoch, flapping, percent, output in rows
        if desc == "Check_MK" or desc.startswith("Polarita ")
    }


def services():
    return query_services(PATH)


if __name__=="__main__":
    print(json.dumps(services()))

"""The Mac hub's hub_* tools for the Hermes connector. mac-hub/bridge_patch.sh copies this file into ~/.hermes/bridge/
(with the absolute mac-hub path filled in below) and adds two lines marked "# mac-hub tools" to server.py, right
after `mcp = FastMCP('Hermes', ...)`, guarded so a missing or broken add-on never stops the Hermes server:

    try: import mac_hub_tools; mac_hub_tools.register(mcp)  # mac-hub tools
    except Exception as _e: print("mac-hub tools not loaded:", _e, file=__import__("sys").stderr)  # mac-hub tools

register(mcp) loads mac_hub.bridge_tools from the mac-hub checkout and adds its seven tools. If that fails for any
reason it writes one line to stderr and adds nothing, so the Hermes connector keeps working. Undo:
`bash <mac-hub>/bridge_patch.sh --revert`. Do not edit the copy in ~/.hermes/bridge by hand; run the patch again.
"""
import importlib
import os
import sys

MAC_HUB_DIR = "__MAC_HUB_DIR__"


def register(mcp):
    try:
        if not os.path.isabs(MAC_HUB_DIR):
            raise RuntimeError("the mac-hub path was not filled in (run mac-hub/bridge_patch.sh)")
        for d in (os.path.dirname(os.path.abspath(__file__)), MAC_HUB_DIR):   # this folder too, defensively
            if d not in sys.path:
                sys.path.append(d)   # appended, so the bridge's own modules always win a name clash
        names = importlib.import_module("mac_hub.bridge_tools").register(mcp)
    except Exception as e:
        print("mac-hub tools: not loaded (%s: %s)" % (type(e).__name__, str(e)[:200]), file=sys.stderr, flush=True)
        return []
    print("mac-hub tools: registered %d tools" % len(names), file=sys.stderr, flush=True)
    return names

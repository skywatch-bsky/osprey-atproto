import pluggy

OSPREY_ADAPTOR = 'osprey_plugin'

# Defined here (not in plugin_manager) so lightweight importers — the
# _stdlibplugin hookimpl modules loaded on the async startup path — can mark
# hooks without importing the sync adaptor's heavy module closure.
hookimpl_osprey: pluggy.HookimplMarker = pluggy.HookimplMarker(OSPREY_ADAPTOR)

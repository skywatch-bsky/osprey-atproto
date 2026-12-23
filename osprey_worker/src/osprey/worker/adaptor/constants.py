import pluggy

OSPREY_ADAPTOR = 'osprey_plugin'

hookimpl_osprey: pluggy.HookimplMarker = pluggy.HookimplMarker(OSPREY_ADAPTOR)

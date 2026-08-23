requiredversion 2.0

proc init { } { }

proc act_Setup { } {
    global outbound_leg
    set dialed_string [infotag get msg_called_number]
    set clean_pstn [string range $dialed_string 1 end]
    set outbound_leg [leg setup $clean_pstn]
}

proc act_PSTNConnected { } {
    global ext_leg
    leg connect leg_incoming
    set ext_leg [leg setup "1001"]
}

proc act_ExtensionConnected { } {
    global outbound_leg ext_leg
    leg connect $ext_leg
    connection create leg_incoming $outbound_leg $ext_leg
}

proc act_Cleanup { } {
    call close
}

set fsm(CALL_INIT,ev_setup_indication) "act_Setup PLACING_OUTBOUND"
set fsm(PLACING_OUTBOUND,ev_setup_done) "act_PSTNConnected CALLING_EXTENSION"
set fsm(CALLING_EXTENSION,ev_setup_done) "act_ExtensionConnected CONFERENCED"
set fsm(any_state,ev_disconnected) "act_Cleanup same_state"

fsm define fsm CALL_INIT

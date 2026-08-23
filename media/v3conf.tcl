requiredversion 2.0
proc init { } { }
proc act_Setup { } {
    global outbound_leg
    set dialed_string [infotag get msg_called_number]
    set clean_pstn "9[string range $dialed_string 1 end]"
    infotag set med_voice
    if [catch {set outbound_leg [leg setup $clean_pstn leg_incoming]} err] {
        puts "leg setup failed: $err"
        call close
        return
    }
    puts "outbound leg setup to $clean_pstn, leg=$outbound_leg"
}
proc act_PSTNConnected { } {
    global outbound_leg ext_leg
    puts "PSTN connected, setting up extension"
    if [catch {set ext_leg [leg setup "1001"]} err] {
        puts "ext leg setup failed: $err"
        call close
        return
    }
}
proc act_ExtensionConnected { } {
    global outbound_leg ext_leg
    puts "Extension connected, creating conference"
    if [catch {connection create leg_incoming $outbound_leg $ext_leg} err] {
        puts "connection create failed: $err"
        call close
        return
    }
}
proc act_Cleanup { } {
    call close
}
set fsm(CALL_INIT,ev_setup_indication) "act_Setup PLACING_OUTBOUND"
set fsm(PLACING_OUTBOUND,ev_connected) "act_PSTNConnected CALLING_EXTENSION"
set fsm(CALLING_EXTENSION,ev_connected) "act_ExtensionConnected CONFERENCED"
set fsm(any_state,ev_disconnected) "act_Cleanup same_state"
fsm define fsm CALL_INIT

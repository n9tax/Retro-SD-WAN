#procedure to announce the number
proc act_Media { } {
    leg proceeding leg_incoming
    leg connect leg_incoming
    media play leg_incoming _your_calling_number_is.au %p[infotag get leg_ani]
}
 
# disconnect the call
proc act_Cleanup { } {
    call close
}
set fsm(any_state,ev_disconnected)  "act_Cleanup  same_state"
set fsm(CALL_INIT,ev_handoff)   "act_Media PLAYBACK"
set fsm(CALL_INIT,ev_setup_indication)   "act_Media PLAYBACK"
set fsm(PLAYBACK,ev_media_done) "act_Cleanup same_state"

fsm define fsm CALL_INIT

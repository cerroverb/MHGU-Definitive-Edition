"""build.py : build subsdk1 (core + every registered monster's code) + the main IPS patch.

  build.py            build into module/out/
  build.py install    also install into the Ryujinx mod folder: exefs/, every data file (monsters', shared packages')
                      (romfs/nativeNX/mhgu_de/<name>.bin, always) and the monsters' assets (romfs/...); PORT_ASSETS =
                      comma-separated packages whose assets to install (default: all, "none" = none)
  PORT_FORGE=1 build.py   the module as a Forge plugin instead: module/out_forge/mhgu_de.nro (for romfs
                      nativeNX/plugins/) and an IPS of the word patches alone (FORGE below; no install)

Hooks: (name, main offset of the hooked instruction). The two instructions at the site
are moved into the trampoline, so they must not be pc-relative or branches (checked).
"""
import concurrent.futures, glob, os, re, shutil, struct, subprocess, sys, tomllib, zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, 'tools'))
import actions, alloc, frenzy4u, nso, paths, se4u, ui_icons

MONSTERS = alloc.monsters()        # registry order (allocations.toml): registry indexes, append order
QUESTS_PER_ENTRY = alloc.QUESTS_PER_ENTRY   # port.h PORT_QUESTS


def package(m):
    """monsters/<package>/package.toml: version, code = C prefix (<code>_register_class, g_<code>_dti), gu_class =
    name of the GU class that runs the monster instead (its donor's: a GU variant, e.g. uEm067_00 for em067_01); a
    package of several entries names each entry's class in [classes] (entry name = code; entries may share one), and
    the GU class of each in [gu_classes] when they run on different ones (Desert Seltas and the Queen)"""
    with open(os.path.join(paths.monster(m['name']), 'package.toml'), 'rb') as f:
        p = tomllib.load(f)
    if m['name'] in p.get('classes', {}): p['code'] = p['classes'][m['name']]
    if m['name'] in p.get('gu_classes', {}): p['gu_class'] = p['gu_classes'][m['name']]
    return p


def gu_class_dti(m, raw):
    """the donor's class DTI (main address) for a gu_class monster, checked against the name in package.toml"""
    want = package(m)['gu_class']
    dti = raw[m['donor_index']]
    pkl = os.path.join(paths.GU_CODE, 'dti.pkl')   # optional (MHGU_Editor study file): DTI address -> {(name, ...)}
    if os.path.exists(pkl):
        import pickle
        names = {n for n, _ in pickle.load(open(pkl, 'rb')).get(dti, ())}
        if want not in names: sys.exit('%s: donor %d runs %s, not gu_class %s' % (m['name'], m['donor_index'],
                                                                               names or '?', want))
    else:
        print('WARNING %s: donor class not checked against gu_class %s (no %s)' % (m['name'], want, pkl))
    return dti


MAIN_IMG = paths.GU_MAIN   # MHGU 1.4 main, flat
MAIN_BUILD_ID = 'FB08F1D20FD1204FE7070672777F869B'
MODULE_BASE = 0x2E19000   # subsdk1 lands where sdk was (Ryujinx log: image 3)
MAIN_BASE = 0x704000      # main (image 1)
MAIN_IMAGE_END = 0x2147000  # text + ro + data + bss
MAIN_TEXT_END = 0x13F1DEC   # text (main's NSO header)
# Only the GAP between main and subsdk1 is fixed: the bases themselves move with the loader (yuzu / Eden put an
# argument area after rtld, so their main is not at 0x704000; Ryujinx's is). Nothing in the module or the IPS uses
# an absolute address: main addresses are relocated by rtld from the module's own base (crt0.S g_main_base,
# main_ref()), hook entries are pc-relative jumps into the entry window (hookwin_asm()), hook returns go through
# rtld-relocated words. MODULE_BASE / MAIN_BASE stay for the gap and for the logs' symbols.txt.
MAIN_GAP = MODULE_BASE - MAIN_BASE
HOOKWIN_SPAN = 0x40000      # entry granularity: `add pc, pc, #X << 18` reaches tramp - site - 8 = X * 0x40000

# Forge plugin build (PORT_FORGE=1, module/forge_plugin.c): the module as out_forge/mhgu_de.nro for romfs
# nativeNX/plugins/, loaded by Forge (github.com/Fexty12573/forge, or MHGU Recomp's own) in place of subsdk1, so it
# can run beside another mod's exefs/subsdk1. The hooks go through forge_hook_create, where a second hook on one
# function is chained, the IPS keeps only the word patches (no jump into a module), and the plugin writes the
# literals that address its tables. Forge puts a plugin anywhere, so there is no fixed gap to main: a main address
# is linked as the module's base + FORGE_MAIN_MARK + offset, an R_ARM_RELATIVE word like any other, which
# forge_plugin.c turns into main's address at start (relocate_main_refs).
FORGE = os.environ.get('PORT_FORGE') == '1'
FORGE_MAIN_MARK = 0x40000000   # past any module offset, so a relocated word tells a main address from one of ours
FORGE_IMPORTS = {'forge_hook_create', 'forge_mem_getMainTextAddr'}   # what the plugin may import
FORGE_NRO = 'mhgu_de.nro'


def main_ref(off):
    """assembler expression for main + off, relocated by rtld (R_ARM_RELATIVE against the module's own base)"""
    if FORGE: return '(__module_start + 0x%x)' % (FORGE_MAIN_MARK + off)
    return '(__module_start - 0x%x)' % (MAIN_GAP - off) if off <= MAIN_GAP else '(__module_start + 0x%x)' % (off - MAIN_GAP)
# install target: the test data dir by default (tools/ryutest.sh); GOG_MOD_ROOT=~/.config/Ryujinx/mods for the real one
MOD_ROOT = os.path.expanduser(os.environ.get('GOG_MOD_ROOT', os.path.join(ROOT, 'ryuroot', 'mods')))
MOD_NAME = 'MHGU Definitive Edition'
MOD_DIR = os.path.join(MOD_ROOT, 'contents', '0100770008dd8000', MOD_NAME)
# the mod's folder before 2.0.0 (MH4U Port): removed by install(), or the emulator loads the module twice
LEGACY_DIR = os.path.join(MOD_ROOT, 'contents', '0100770008dd8000', 'MH4U Port')

HOOKS = [
    ('em_create', 0x4EBCC),    # monster factory (DTI table 0x1731e2c)
    ('quest_prep', 0x68A70),   # quest spawn prep: requests enemy\em%03d_%02d.arc for id r1
    ('em_arc_request', 0x15334C),  # (mgr, id): kind-48 arc request used by the quest loader (aQuest/sQuest)
    ('em_record', 0x69C258),   # (res, index): per-index record of the global resource [[g]+0x2590] -> enemy+0x7628
    ('file_id', 0x152960),     # (_, fileId) -> resource: serves the monsters' file IDs (port.c, data file FILE)
    ('gear_pwl', 0x272910),    # rPlayerWeaponList load exit: Gogma HBG / SA motion sets (gear.c)
    ('stats_add', 0x3A75FC),   # quest-end tally: index from 0x50b64 (obj+0x114/0x116+index*8, no bound)
    ('hunt_all_slot', 0x3A7BD8),  # same tally, hunt-all branch: a slot naming a stand-in counts its monster (main.c)
    ('stats_hunted', 0x3A3930),  # reads the same array (lost in a comment by 0815499, restored 2026-10-26)
    ('size_data', 0x6880C),    # em_size_scale_data cached (r0): the save slots' size records = the monsters' (main.c)
    ('save_hunts', 0x523104),    # save hunts + captures by ID (bound 136): 0x59 -> its save slot 0x1064 (save.c)
    ('save_hunts_id', 0x526DD4),     # save hunts by ID (bound 136; 0x560418 and 5 more callers) (save.c)
    ('save_captures_id', 0x526E44),  # save captures by ID (bound 136; the Hunter's Notes page's "captured") (save.c)
    ('save_size_read', 0x526F48),    # save size record by ID, NO bound: a ported ID -> its slot or the store (save.c)
    ('size_lookup', 0x67310),        # a size record's crown and cm by ID: a ported ID has no element of its own (save.c)
    ('save_add_hunts', 0x526D94), ('save_add_captures', 0x526E00),  # quest-end writer 0x38d990 (one caller each): a
    ('save_size_max', 0x526EB0), ('save_size_min', 0x526EF8),       # leased slot's numbers go to the store (save.c)
    ('save_loaded', 0x3E77F0),   # after the character load 0x51dbb4 (caller 0x3e77b0): leases end, log (save.c)
    ('save_writing', 0x3E7630),  # before the character save 0x51d0a0 (caller 0x3e75f8): log (save.c)
    # the mod's own save files (savefile.c, notes/mod-save-format.md): GU's slot pack and parse, its save thread's
    # write (once savedata is mounted) and read (at its common exit, still mounted)
    ('save_pack', 0x3E0EA4),     # 0x3e0ea4(scene, stream, flag): a character packed into its slot: the slot marked
    ('save_parse', 0x3E0DB8),    # 0x3e0db8(scene, stream): a slot parsed: its file merged in first
    ('save_parsed', 0x3E0E64),   # after 0x3e77b0 in 0x3e0db8: the slot put back as read, the item box logged
    ('item_box_load', 0x19A4EC),  # sItemBox's loader (one caller, in 0x3e77b0): slots 2300.. cleared, the file's laid
    ('item_box_new', 0x198DA8),   # sItemBox's new-character init (one caller, 0x5217d0): slots 2300.. cleared
    ('item_box_sort', 0x199AE4),  # sItemBox's sort: 4600 slots, its sorted copy's new place (items.c)
    ('item_box_total', 0x199048),  # sItemBox's total count of an ID: the slot count read once (itembox.c)
    ('equip_box_empty', 0x142A38), ('equip_box_first_empty', 0x142938),  # sEquipBox's empty-entry scans: the size
                                                                          # read once (equipbox.c)
    ('alchemy_skip', 0x6E0FAC),  # the Melding Pot's list builder 0x6e0c44, its loop over the box: entries of another
                                 # type skipped (equipbox.c, MID_EXIT)
    ('equip_box_boot', 0x3D9280),  # the boot's creation of sEquipBox, before its ctor (r0 = the object, 0 = no room)
    ('equip_box_load', 0x14B0B0),  # sEquipBox's loader (one caller, in 0x3e77b0): entries 2000.. cleared, the pair's laid
    ('save_write', 0x877C58),    # 0x877c20 after the mount (r4 = the manager): the split, the mod's file written
    ('save_read', 0x877B60),     # 0x8778cc's common exit (r4 = the manager): the mod's files read
    ('set_action', 0x76154),   # enemy setAction(this, cat, num, mode): diagnostic log of em089 action changes
    ('set_target', 0xC6E14),   # enemy setTarget(this, kind, sub, param, slot): em089 arena points -> emd stage-19 table
    ('stage_path', 0x15339C),  # stage arc path builder: alias stage -> its folder while the quest runs (stage_alias.c)
    ('stage_maprec', 0x61C394),  # cUIOEnlargeMap setup: per-area map record -> 4U m19 scale / offset (stage.c)
    ('stage_wholerec', 0x61B608),  # cUIOEnlargeMap setup: whole-map record -> scale 60000 / 40000 (4U m19) (stage.c)
    ('stage_name_list', 0x614840), ('stage_name_quest', 0x6149C8),  # stage-name index stores: the alias's name
    ('stage_name_board', 0x613410),                                 # for its quests (stage_alias.c)
    ('quest_unlocked', 0x3B2194),   # in 0x3b2174(_, id), before its check call: 1 for our quests (MID_EXIT)
    ('quest_clear_fix', 0x388D40),  # results-scene clear write: rename the freshly loaded quest list first
    ('quest_group_append', 0x39BB6C),  # quest_group parser exit (r4 = the list): append the quest_append quests,
                                       # then the quest_slots renames (placeholder 1011009 -> quest 11491)
    ('tour_board', 0x3BB318),    # a listed quest onto its star board: our tours lead theirs (quest.c)
    # the Hub counter's Frenzy row (apex_tab.c): the category builder's cursor setup, its input 0x7838c0 and draw
    # 0x616164 by our rows, the confirm's row -> GU's slot
    ('apex_tab_rows', 0x78381C), ('apex_tab_input', 0x7838C0), ('apex_tab_pick', 0x782018),
    ('apex_tab_draw', 0x616164),
    ('apex_dev_hdr_seq', 0x617E94), ('apex_quest_hdr_seq', 0x618408),     # Special Permit screens in Apex mode:
    ('apex_dev_hdr_text', 0x617EC0), ('apex_quest_hdr_text', 0x618434),   # red Apex Deviants headers, no ticket
    ('apex_list_tickets', 0x782E04), ('apex_card_text', 0x613790),       # column, the label on the card (apex_tab.c)
    ('apex_free_all', 0x3B63CC), ('apex_free_release', 0x3B6710),   # Apex mode off before GU frees the boards'
    ('apex_free_pass', 0x3BA900), ('apex_accept', 0x784FD0),        # lists, and at the accept (quest.c)
    ('quest_award_star', 0x3B87EC),  # clear-award counter 0x3b85d8, r9 = the ID's star: a ported hub G quest counts
                                     # under its questData star (Black Diablos' 113NN on G4, quest.c)
    ('quest_award_dup', 0x3B9718),   # the same counter's later-twin walk, answered from a table (quest.c, MID_EXIT)
    ('intruder_came', 0x3A1808), # scheduler state 6, an intruder slot spawned (r1 = the manager): MH4U's second
                                 # intruder armed on our tours (quest.c)
    ('notes_unlock_check', 0x554DA4),  # Hunter's Notes unlock condition (talk action 6 / condition 44): log entry 123
    ('notes_list_visible', 0x5B0BD4), ('notes_list_new', 0x5B0A44),      # Notes list screen: an entry past the save map
    ('notes_new_clear', 0x5B0AD4), ('notes_em_unlocked', 0x524770),      # has no bit (notes.c; MID_EXIT below)
    ('smithy_list', 0x6F9644),  # smithy list builder 0x6f9438's exit: ported entries by rarity, display only (gear.c)
    ('gear_kire_slash', 0xF4724),  # LevelData slash getter (vt+0x80), the sharpness table's only reader: KIRX rows (gear.c)
    ('utf8_null_guard', 0x7CA340),  # (out, s, n) UTF-8 helper: s = NULL -> "" (abandon crash safety net, stage.c)
    ('stage_gimmicks', 0x50249C),   # stage gimmick shell spawner (Fortress st003/004/006/007/008): log only (stage.c)
    ('dmg_sub', 0x98AF4),      # diagnostic: enemy HP -= pending damage (main.c)
    ('dmg_special', 0x98AC4),  # diagnostic: damage diverted (0x8187c true), no HP subtraction
    ('set_hp', 0x9A764),       # diagnostic: enemy setHP(this, value)
    ('add_hp', 0x9A7B8),       # diagnostic: enemy addHP(this, delta)
    ('name_index', 0x55BDA4),  # (mgr, id) -> monsterName GMD entry (= 0x50b64(id)); 137 -> EM089_NAME_ENTRY
    ('bgm_select_a', 0x4DE1BC), ('bgm_select_b', 0x4E4524),  # the four calls of the battle theme selector
    ('bgm_select_c', 0x4E567C), ('bgm_select_d', 0x4E5B00),  # 0x4e60d4(ctl, boss entry, u8 *has, u32 *id): its id ->
                                                             # a registered monster's (bgm.c; issue #57)
    ('bgm_stqr', 0xB6D72C),    # (stqr, id) -> sequence: its bgm_ids looked up in its own STQR (bgm.c)
    ('bgm_play', 0x4E34A4),    # sSoundControl play stream request: 4U's spotted loop for frenzy / Apex monsters, log
                               # while their quests run (bgm.c)
    ('stage_spear_count', 0x502694), ('stage_siege_phase', 0x3A5EC4), ('stage_dragonator_fire', 0x503BB0),  # stage_gimmick.c
    ('stage_cart_request', 0x497040), ('stage_cart_avail', 0x495B40), ('stage_cart_tick', 0x495D0C),  # stage_cart.c
    ('stage_cart_place', 0x495D6C),  # stage_cart.c: riders carried with the pose the collision was just placed with
    ('stage_cart_ground', 0x2E85A4), ('stage_cart_air', 0x2E86FC),  # stage_cart.c: deck backstop for riders, log
    ('stage_frame', 0x503C7C),  # stage_doors.c (+ stage_cannon.c tick)
    ('stage_kobj_bcast', 0x500D18),  # quest-start KowareObj command 0: held in the alias's areas (stage_alias.c)
    ('stage_ceiling', 0x8F3A4),     # area-move setup 0x8f004: the host's mCeilingArea -> the map's (stage_alias.c)
    ('stage_walk', 0x8F40C),        # the same setup, the type after vt slot 227: a fly-out / fly-in of a [stage]
                                    # walk_areas area walks (type 2, stage_alias.c)
    ('stage_walk_watch', 0x9549C),  # the area move's per-frame time-out counter (entry): such a walk that cannot
                                    # reach its exit flies after all (stage_alias.c)
    ('stage_direct', 0xB317C),      # (enemy, area, next) "no direct exit" by the host map's table -> the map's links
    ('stage_ai_case', 0x857F8),     # EMC op 0x2a's stage: Red Khezu / Purple Gypceros read 4U 2's number on their alias
    ('stage_bit26', 0xA6FBC),       # wall contact search a6d28, before its vt slot 184 call: 4U's bit-26 rule on a
                                    # [stage] wall_bit26_4u map (MID_EXIT, stage_alias.c)
    ('stage_noclimb_wall', 0xA6FA4),  # the same search, a contact that shares a bit with the search's: a map's climb
                                      # rule drops no_climb_walls' walls for other species (MID_EXIT, stage_alias.c)
    ('stage_noclimb_ceil', 0xBDFA4),  # ground probe bdf1c after 0x49ba8 wrote the surface above (rec+0x940..): no
                                      # hang / cling ceiling for other species under a climb rule (stage_alias.c)
    ('stage_noclimb_posture', 0xBC8B0),  # setPosture(this, p) entry: log only, a wall / ceiling posture of another
                                         # species under a climb rule (stage_alias.c)
    ('stage_cannon_ready', 0x503B88), ('stage_dragonator_post', 0x503A5C), ('stage_cannon_shot', 0x46365C),
    ('stage_shell_dtor', 0x4A18B4), ('stage_kobj_extra', 0x4FDF7C), ('stage_cleanup', 0x4FF074),  # stage_cannon.c
    ('stage_demolisher_pose', 0x466618), ('stage_demolisher_efx', 0x466B9C),  # stage_demolisher.c (uShellPlcom_011)
    ('em089_tar_dmg', 0x2F1C64), ('em089_tar_struggle', 0x2BBA74), ('em089_tar_mash', 0x2BBB00),
    ('em089_tar_webpost', 0x2826F4),  # em089_tarhunter.c: Gogmazios' tar on hunters on GU's web status
    ('em089_tar_shellpost', 0x44CDD0),  # em089_tarhunter.c: the player shell's post itself (vt+0x158)
    ('em089_tar_hudicon', 0x634C60),  # em089_tarhunter.c: HUD status slot 2 before its cell store: web = 4U tar icon
    ('item_data_loaded', 0x19237C),  # rItemData load exit (r4 = this): Gogmazios materials in DUMMY items (items.c)
    ('gui_message_new', 0xB83798),   # rGUIMessage factory's vptr store: a vtable copy whose load slot 11 adds
                                     # their names to itemData_<lang> after GU's load (items.c)
    ('bui_record', 0x3A3874),  # (quest, em id) -> break reward record: em089's own for 0x59 (items.c)
    ('gear_armor_series', 0x129994), ('gear_armor_create', 0x4BFEE0), ('gear_armor_process', 0x4C0360),  # gear.c:
    ('gear_skill_type', 0x4CEE64), ('gear_skill', 0x4CE98C),   # table load exits (r4 = res): Gogma records appended
    ('gear_deco', 0x191A20), ('gear_deco_create', 0x4C0CB0),   # rDecoData / rDecoCreateData: the Arcane jewels
    ('gear_has_skill', 0xE0DA0),   # (skills, id) -> has skill: Enlightened Blade counts as Element / Status Atk Up
    ('em067_01_act', 0xF78F98),    # uEm067_00 slot 125 action dispatcher: Tigerstripe (variant 1) action / motion
                                   # log (monsters/tigerstripe_zamtrios/module/em067_01_diag.c)
    ('em067_01_post', 0x48C4F0),   # shell request post: no 2/7 tremor for Tigerstripe, as 4U (em067_01_gaps.c);
                                   # restores the variant byte at the three ball posts
    ('em067_01_ball', 0xF72700),   # Tigerstripe's paralysis balls: GU's variant-0 post path (em067_01_shells.c)
    ('em067_01_ball43', 0xF735C0),
    ('em067_01_ball42', 0xF73870),
    ('em067_01_end', 0xCA118),     # base "no case" thunks -> slot 247: Tigerstripe's actions GU lacks run instead
    ('em067_01_end7', 0xCA10C),    # (em067_01_moves.c)
    ('em067_01_amove', 0x8F004),   # area move setup / transfer: Tigerstripe log lines (em067_01_diag.c)
    ('em067_01_atransfer', 0xB5D6C),
    ('em057_01_act', 0xF03620),    # uEm057_00 slot 125 action dispatcher: Stygian Zinogre (variant 1) action / motion
                                   # log and its own actions (monsters/stygian_zinogre/module/em057_01_diag.c, _moves.c)
    ('em057_01_remap', 0xEEF31C),  # uEm057_00 slot 127 action remap: 4U's remap for variant 1 (em057_01_moves.c)
    ('em057_01_atk', 0x7DC2C),     # GU attackEx: Stygian's attack indices in the GU handlers it keeps (em057_01_fix.c)
    ('em057_01_start', 0xEEFED0),  # uEm057_00 slot 129 action start: 4U's start work for variant 1 (em057_01_start.c)
    ('em057_01_glow', 0xEF3214),   # uEm057_00 slot 132 material charge glow (GU only): skipped for variant 1 (_fix.c)
    ('em057_01_sndvar', 0xB1D1C),  # uFestaEnemy slot 282 sound-call condition getter: 4U's vars 30 / 100 (_fix.c)
    ('em057_01_efx', 0xF060C4),    # uEm057_00 slot 116 effect gateway: 4U Stygian's records for variant 1 (_efx.c)
    ('em057_01_pstance', 0xEF4484),  # mid hooks (return 0) at GU's pillar frame loops, whose posts GU removed: the 4U
    ('em057_01_pwalk1', 0xEF6450),   # posts for variant 1: charge stance 1/6.. (ef4280 step 1), charge walk 2/40 steps
    ('em057_01_pwalk2', 0xEF6338),   # 1 / 2 (ef62e4) (em057_01_posts.c)
    ('em057_01_vparams', 0xEFA930),  # orb family efa930 (= 4U 0x84c280) entry: keeps its 4U parameters, then mid hooks
    ('em057_01_volley1', 0xEFAA6C),  # at its frame-88 / frame-58 posts (GU posts no orb for variant 1): Stygian's orbs
    ('em057_01_volley2', 0xEFAAB4),  # (em057_01_posts.c, em057_01_shell046.c); Apex Zinogre's too (apex_orbs.c)
    ('apex_zinogre_shot1', 0xF00D50),  # the same two posts in f00c6c, efa930's twin that runs his thunderbug shots
    ('apex_zinogre_shot2', 0xF00E40),  # 7/33 34 66 87: Apex Zinogre's orbs (apex_orbs.c)
    ('em057_01_psl', 0x70028),     # uFestaEnemy slot 75 PSL post (uEm057_00's too): 4U's ground set for variant 1 (_efx.c)
    ('em005_01_beam', 0xD2E3EC),   # uEm004_00 beam handler d2e0b4, step 1 every frame: 4U Black Gravios' heat burst
                                   # (monsters/black_gravios/module/em005_01_beam.c)
    ('em005_01_spit', 0xD2C734),   # uEm004_00 spit d2bd2c, step 1 every frame: 4U's gas puff at frame 150
                                   # (monsters/black_gravios/module/em005_01_spit.c)
    ('em005_01_laser', 0xD2DFE0),  # uEm004_00 7/57 / 7/71 d2da3c, before its frame-160 shell post: 4U's laser look
                                   # em041_101 (monsters/black_gravios/module/em005_01_laser.c)
    ('em005_01_act', 0xD31128),    # uEm004_00 slot 125 action dispatcher: Black Gravios (variant 1) action / motion
                                   # log (monsters/black_gravios/module/em005_01_diag.c)
    ('b0gate', 0x70050),           # uFestaEnemy slot 75 PSL post, after its request setup: the ports' 4U effect
                                   # records only under their 4U condition bit (module/b0gate.c: Black Gravios, Tidal
                                   # Najarala, Shrouded Nerscylla, the Desert Seltas Queen)
    ('em005_01_objlog', 0x3A7ED8), # quest tally 0x3a75c8 after its objective loop: Black Gravios' objectives (log;
                                   # em005_01_diag.c)
    ('em005_01_eat_pre', 0xD27D58),   # uEm004_00 1/18 (d27c8c) around its 0x9cf7c(this, 1) call: Black Gravios'
    ('em005_01_eat_post', 0xD27D64),  # 4U eating cost (em005_01_fx.c)
    ('em007_01_act', 0xD35E58),    # uEm007_00 slot 125 action dispatcher: Monoblos (variant 1) action / motion log
                                   # (monsters/monoblos/module/em007_01_diag.c); Black Diablos (variant 2): his log and
                                   # 2/17 (monsters/black_diablos/module/em007_02.c em007_02_act)
    ('em007_01_motion', 0xD38C0C), # uEm007_00 slot 130, every frame: his attacks tied to motions (em007_01_mv_j.c)
    ('em007_01_parts', 0xD39FC8),  # uEm007_00 slot 132, every frame: GU's parts states, which skip variant 1: his mesh
                                   # groups by his 4U rows (monsters/monoblos/module/em007_01_mat.c)
    # Black Diablos (uEm007_00 variant 2; monsters/black_diablos/module/em007_02.c): variant 0's branch at GU's variant
    # loads of slot 132 (parts states), slot 119 (broken horns) and slot 86 (shell preload 112), the load's offset
    # pointed at a zero byte; his 4U eating cost around 1/5's 0x9cf7c(this, 1) call
    ('em007_02_parts', 0xD39FD8), ('em007_02_horns', 0xD359C0), ('em007_02_preload', 0xD48404),
    ('em007_02_eat_pre', 0xD3AA20), ('em007_02_eat_post', 0xD3AA2C),
    # Blue Yian Kut-Ku (uEm008_00 variant 1; monsters/blue_yian_kut_ku/module/em008_01.c): his 4U eating cost around the
    # 0x9cf7c(this, 1) calls of GU Yian Kut-Ku's two eating actions 1/18 d4aa9c / 1/21 d4abfc (slot 125 d52f50 ->
    # d4b040, table d4b068; until 2026-11-29 wrongly at d576b8.. = Gypceros' uEm009_00 twins)
    ('em008_01_eat_pre', 0xD4AB08), ('em008_01_eat_post', 0xD4AB14),
    ('em008_01_eat_pre2', 0xD4AC68), ('em008_01_eat_post2', 0xD4AC74),
    ('em008_01_act', 0xD52F50),    # uEm008_00 slot 125 action dispatcher: Blue Yian Kut-Ku's action / motion log only
    # Red Khezu (uEm003_00 variant 1; monsters/red_khezu/module/em003_01.c): slot 86's shell preload (d236bc, em 3
    # variant 0 only) at its else path d23724; his 4U eating costs around the 0x9cf7c(this, 1) calls of 1/11 (d13c20)
    # and 3/82 (d182d8); his action / motion log at slot 125 d227d0
    ('em003_01_preload', 0xD23724),
    ('em003_01_eat_pre', 0xD13C18), ('em003_01_eat_post', 0xD13C24),
    ('em003_01_eat_pre2', 0xD182D0), ('em003_01_eat_post2', 0xD182DC),
    ('em003_01_act', 0xD227D0),
    # his own shots, which GU's twins aim but never post (monsters/red_khezu/module/em003_01_shots.c): right after the
    # aim 0xc1190 of d1d200 (7/47 7/54 7/75) and d1ef4c (7/83..85), `mov r0, r4; bl 0xb0a84` replayed
    ('em003_01_ball_a', 0xD1D5AC), ('em003_01_ball_b', 0xD1F390),
    # 7/76's 4U frame-85 ball (uShell001 80) in d17010's step 1, before its frame-96 test; 7/65 (d199b4 mode 1): mode 0
    # on the pair before each of GU's three mode tests, the posts marked for his family-101 copy (module/shellswap.c);
    # 7/86's 4U kind-106 post at the end of d1f3ec's step 1
    ('em003_01_k76', 0xD17128),
    ('em003_01_k65a', 0xD19AF4), ('em003_01_k65b', 0xD19BC8), ('em003_01_k65c', 0xD19CB0),
    ('em003_01_k86', 0xD1F5E8),
    # his AI condition 3's stage read (slot 133 d221ec, case 3: `ldr r0, [r4]; ldr r1, [r0, #0x9c]` before the vt slot
    # 39 call): on his alias its 254 branch (MID_EXIT, module/stage_alias.c port_ai_stage)
    ('em003_01_cond3', 0xD22294),
    # his entry (slot 137 d1360c, the same `ldr r0, [r4]; ldr r1, [r0, #0x9c]` before its slot-39 call): GU's fixed
    # stage-7 / 14 position left out for him, 4U's slot 54 reads no stage (MID_EXIT, em003_01.c)
    ('em003_01_entry', 0xD1361C),
    # Purple Gypceros (uEm009_00 variant 1; monsters/purple_gypceros/module/em009_01.c): his 4U eating cost around the
    # 0x9cf7c(this, 1) calls of 1/18 (d576c0) and 1/21 (d57928); his action / motion log at slot 125 d6059c
    ('em009_01_eat_pre', 0xD576B8), ('em009_01_eat_post', 0xD576C4),
    ('em009_01_eat_pre2', 0xD57920), ('em009_01_eat_post2', 0xD5792C),
    ('em009_01_act', 0xD6059C),
    # his own 4U shots (monsters/purple_gypceros/module/em009_01_shots.c; the families swapped by module/shellswap.c):
    # 7/23's variant skip of its shell-120 post (d5e384 mode 2, r1 = 0xb5f5 before the load at d5e4a8: a zero byte),
    # the clouds' slope limit after GU's `vmov.f32 s4, #10.0` in the shell classes' 121 posts d62cc0 / d63ccc, and
    # the 4U sloped-ground drift 700 in the new cloud's param reader d6451c (shell44's vt +0x14c) at its last store,
    # and its 4U sloped element mask on the effect request of the cloud init 0x422e5c (its 0x4a1d34 call)
    ('em009_01_shot23', 0xD5E4A0), ('em009_01_slope_a', 0xD62D9C), ('em009_01_slope_b', 0xD63DA8),
    ('em009_01_drift', 0xD645B0), ('em009_01_cloudfx', 0x423138),
    # his crest's 4U durability at G: the part HP init 0x99db8 (GU's twin of 4U 0x93e74c) at its entry (em009_01.c)
    ('em009_01_crest', 0x99DB8),
    # his AI condition 0 (slot 133 d569b8 past its frame setup, `mov r10, r0; ldr r0, [pc, #0x278]`): 4U's walk point
    # pick and query (0x6ffa74 / 0x701aa8) answered by em009_01.c (MID_EXIT): stage 2 on his alias, stage 3 on GU's
    # own Primal Forest
    ('em009_01_cond0', 0xD569E0),
    # his charged crest (em009_01.c section 6): slot 132 d61514 before its light countdown (MID_EXIT past it while
    # charged), slot 129 d565f8's entry (the light set again at an action start), slot 130 d60680 at its charged
    # tail (d613b4: the unit) and at its 12-frame reset (d61468: his 4U effect posted)
    ('em009_01_light', 0xD61614), ('em009_01_lightset', 0xD565F8),
    ('em009_01_fxself', 0xD613B4), ('em009_01_crestfx', 0xD61468),
    # Pink Rathian (uEm001_00 variant 1 of em 1; monsters/pink_rathian/module/em001_01.c), one handler each for her and
    # Azure Rathalos (variant 1 of em 2, monsters/azure_rathalos: his own shell families are a module/shellswap.c
    # user, no hook of his own): slot 86's shell preload (d0ca90, variants 0 / 2 / 4 only) at its tail d0cbc0; slot
    # 129's partner calls (cf0658: GU's default Rathalos for every ID it does not know) at the `mov r0, r4; bl` pair of
    # each of its seven 0xbe5ec / 0xbe9e8 calls (4U's partner map, Pink <-> Azure); their action / motion log at slot
    # 125 cf1550
    ('em001_01_preload', 0xD0CBC0),
    ('em001_01_partner_a', 0xCF0D34), ('em001_01_partner_b', 0xCF0F2C), ('em001_01_partner_c', 0xCF0FDC),
    ('em001_01_partner_d', 0xCF1030), ('em001_01_partner_e', 0xCF10A4), ('em001_01_partner_f', 0xCF1118),
    ('em001_01_partner_g', 0xCF1150),
    ('em001_01_act', 0xCF1550),
    # their AI condition 2's stage (slot 133 cf48d8, case 2: `mov r6, #0; cmp r0, #0` right after its vt slot 39 call):
    # the core's port_ai_stage in r0, so 4U's stage-5 case (GU's 182) runs on the Heaven's Mount alias (em001_01.c)
    ('em001_01_cond2', 0xCF48E8),
    ('em068_01_act', 0xF8903C),    # uEm068_00 slot 125: Tidal Najarala (variant 1) log, 4U's 7/20 speed (monsters/tidal_najarala/module/em068_01.c)
    ('em068_01_start', 0xF7CED8),  # uEm068_00 slot 129 action start: her water scales GU dropped
    ('em068_01_fire', 0xF7D634),   # uEm068_00's scale request: her launches of 7/60 7/61 7/25
    ('em068_01_blast', 0xF85944),  # 7/24's blast post: GU's variant-0 path for her (mid hooks, return 0)
    ('em068_01_blast2', 0xF85AA4),
    ('em068_01_rx', 0xA134C),      # the reaction runner: her reactions hold 60 frames longer, as 4U's tables
    ('em068_01_drop', 0x41B1DC),   # EmBase36 when a scale's end time is out: her 3 % shiny drop
    ('em068_01_psl', 0x700D4),     # uFestaEnemy slot 75 PSL post, its PEL u branch: her effects on the ground, her ground set (em068_01_fx.c)
    ('em068_01_pslc', 0x70068),    # the same post, its PEL c branch: GU's common effects take her ground set (em068_01_fx.c)
    ('em068_01_pair', 0xB0170),    # the pair motion start: a longer blend when her slither is cut short (em068_01.c)
    ('em068_01_pair2', 0xB0230),   # the pair started again at a quadrant change, GU's blend 0: keeps that longer blend (em068_01.c)
    ('em068_01_spit403', 0xF8672C),  # her spit f861b0, its start of 0x403 with blend 0: 8 frames (em068_01.c)
    ('em070_01_act', 0xFAE550),    # uEm070_00 slot 125: Shrouded Nerscylla (variant 1) log (monsters/shrouded_nerscylla/module/em070_01.c)
    ('em070_01_line', 0xF9F3EC),   # uEm070_00 slot 130's web line sound, GU's variant test: GU's variant-0 path for her (mid hooks, return 0)
    ('em070_01_line2', 0xF9F534),
    # the Apex monsters (variant 3 of their parents): the parent's variant in the variant byte after GU's setup stores it
    # (monsters/apex/module/apex_alias.c; mid hook, returns 0)
    ('apex_alias_setup', 0x6FB48),
    # Gravios' class picks its per-frame slots 123 / 124 by the full ID (5 / 4): Apex Gravios 0x305 takes Gravios' (MID_EXIT)
    ('apex_gravios_s123', 0xD317C4), ('apex_gravios_s124', 0xD317F4),
    # Apex Deviljho's breath hits (monsters/apex/module/apex_shells.c; mid hooks, return 0): uEm043_00 0xe7cb10
    # (r2 = its Apex flag) and its line stepper 0xe771dc past the ground stores
    ('apex_breath_mouth', 0xE7CB30), ('apex_breath_line', 0xE77410),
    # Apex Rajang's boulder (apex_shells.c; entry hook, returns 0): uEm023_00 slot 129 starts 1/60 / 1/61 as 1/63 / 1/57
    ('apex_rajang_rock', 0xDE5384),
    # G-rank Crimson Fatalis (uEm013_00 variant 6): variant 1's branch where GU switches on 0 / 1 / 2 only
    # (monsters/g_crimson_fatalis/module/em013_06_alias.c): slot 86's shell preload and slot 79's flags (MID_EXIT),
    # four shot posts (register rewrites, one MID_EXIT)
    ('em013_06_preload', 0xD8E334), ('em013_06_flags', 0xD8E0F8), ('em013_06_shot_d', 0xD89840),
    ('em013_06_shot_a', 0xD831CC), ('em013_06_shot_b', 0xD851C4), ('em013_06_shot_c', 0xD89320),
    # its 4U em117 behaviour (entry hooks, return 0 = GU's body runs on): slot 118 spawn setup, slot 119 state frame
    # (em013_06_state.c), slot 130 prominence (em013_06_frame.c), the hitzone switch 0xd815d0 (replaced for it), the
    # cat-7 dispatcher for 7/74..76 (em013_06_moves.c), the destructors (slots 0 / 1: its heat haze filter killed,
    # em013_06_zone.c); its stepfire through the core b0gate's post list
    ('em013_06_spawn', 0xD808F0), ('em013_06_state', 0xD81A08), ('em013_06_frame', 0xD80EEC),
    ('em013_06_meat', 0xD815D0), ('em013_06_act7', 0xD8BC74), ('em013_06_dtor', 0xD807F0),
    ('em013_06_delete', 0xD80844),
    ('seltas_ds_act', 0xFDC074),   # uEm076_00 slot 125: Desert Seltas (variant 1): his 4U entry and death (monsters/desert_seltas/module/seltas.c)
    ('seltas_dsq_react', 0xF9BE10),  # uEm069_00 category 10, which GU ends at once for a variant: her 4U reactions (seltas_react.c)
    # their own 4U shots (monsters/desert_seltas/module/seltas_shots.c): GU's variant skips before a post (MID_EXIT: on to
    # the post) and the marks (the swap itself: module/shellswap.c, below)
    ('seltas_shot_a', 0xFD531C), ('seltas_shot_b', 0xFD6130), ('seltas_shot_c0', 0xFD7C78), ('seltas_shot_c', 0xFD7F30),
    ('seltas_shot_d', 0xFD8240), ('seltas_shot_e', 0xFD86E4), ('seltas_shot_q', 0xF987D0),
    ('seltas_shot_q1', 0xF96BC4), ('seltas_shot_q2', 0xF96C74), ('seltas_shot_q3', 0xF96D24),
    ('seltas_shot_qm', 0xF96B14),  # her 7/15 / 7/34 (modes 1 / 2) past the gate to 7/9's three shots (seltas_shots.c)
    ('seltas_shot_g', 0xFDCBE4),   # GU's Seltas shell class 0xfdca90, before its ground-splash post 0x13a: his own splash
                                   # (seltas_shots.c, 0.1.8)
    ('seltas_shot_g2', 0xFC6C00), ('seltas_shot_g3', 0xFC6DE0),  # GU's Seltas shell callback 0xfc6a30, before its two
                                   # posts of the unit's 0x13a; GU's Queen shell class 0xf9dc80, before its 0x128 post:
    ('seltas_shot_qg', 0xF9DD9C),  # their own ground splashes (seltas_shots.c, 0.1.10)
    # GU's shell request (module/shellswap.c): a port's own family copies for its posts: the start after its entry
    # (Tigerstripe's hook; a port that takes every post of an id: the Desert Seltas' 0x13a, G-rank Crimson Fatalis'
    # 0x86 / 0x87), the def read and the exit
    ('shellswap_any', 0x48C4F8), ('shellswap_req', 0x48C5E4), ('shellswap_end', 0x48C54C),
    ('seltas_sting', 0x4E5240),     # sSoundControl 0x4e51c8 before its discovery sting: none for her dug-out male
                                    # (seltas.c, 0.1.15)
    ('seltas_mark', 0x4E4B18),      # sSoundControl's scan, its clear of a unit's announce mark: kept for her Desert
                                    # Seltas while she fights (seltas.c, 0.1.16)
    # the pair (seltas_pair.c): the Queen's call of a Seltas by its full ID (0xbe5ec; her calls at lr 0xf8c17c /
    # 0xf962dc: ID 0x14c for a Desert Queen), uEm076_00 slot 152 (stay with the Queen: hers found by em number) and
    # his 6/3 jump out of the sand at her call (0xfd4594: her frame, not his own, as 4U's)
    ('seltas_dsq_call', 0xBE5EC), ('seltas_ds_stay', 0xFC768C), ('seltas_ds_popout', 0xFD4594),
    # her hold points (seltas_hold.c, 0.1.19): her action dispatcher and GU's twin of 4U 0x798fe0 in her 16/5
    ('seltas_dsq_hold', 0xF9C8B4), ('seltas_dsq_hold3', 0xF9BAF4),
    ('gear_listed_set', 0x524980), ('gear_listed_get', 0x5249F4),  # the smithy's armor "listed" save bits: a record past their 576 is kept in the mod's store (gear.c)
    ('enemy_drop_log', 0xAC0EC),   # the item drop (shiny), entry: log only, ported monsters (port.c)
    ('dala_dmg_end', 0x98E44),     # enemy damage update 0x97ddc, after the rage add, before the reaction dispatcher
                                   # (r0 = this): Dalamadur tail rage -> head, shared reactions (dala_react.c)
    ('dala_heat_zone', 0x6A160),   # (mgr, area, pos) heat-aura zone test (Teostra only): 1 inside the Dalamadur
                                   # head's zone (dala_head25.c)
    ('dala_map_pos', 0xC09C8),     # (out, obj) object position getter: the map icon loop's call (lr 0x61a110) gets
                                   # the Dalamadur halves' 4U icon joints (dala_head25.c)
    ('dala_ground_pre', 0x2E8590), # hunter ground function 0x2e846c before its ray query (r4 hunter): Dalamadur's
                                   # walk ground off for the ray, back on at dala_ground (dala_walk.c)
    ('dala_ground', 0x2E85AC),     # hunter ground function 0x2e846c after its ray query (r0 hit, r1 ground y, r4
                                   # hunter, r5 &[sp+0x1c]; after stage_cart_ground): 4U's ground windows on
                                   # Dalamadur's body for local and remote hunters (dala_walk.c)
    ('dala_cam_begin', 0x26934),   # quest camera collision step entry / its only exit: Dalamadur's walk ground off
    ('dala_cam_end', 0x26E34),     # during the camera's stage sweep, as 4U's camera never sees it (dala_walk.c)
    ('dala_camtilt_begin', 0x238E0),  # quest camera terrain tilt (ground ray under the hunter) entry / its only
    ('dala_camtilt_end', 0x23938),    # exit (r4 camera): the walk ground off for its ray (dala_walk.c)
    ('icon_set', 0x56EF58),    # icon setter 0x56ef50 after its push: UI indexes 196.. = our atlas (icons.c)
    ('board_icon', 0x3A3178),  # (_, quest board byte) -> UI index + 1: bytes 200.. = our atlas (icons.c)
    ('board_byte', 0x6132E0),  # board loop before that call: no hyper badge for our bytes (icons.c)
    ('tex_bind', 0xA4FB10),    # in sprite texture bind 0xa4faf0 (sprite, ID): our icon sprites keep our atlas
                               # (icons.c, MID_EXIT)
    ('tex_entry', 0xB80FD0),   # .gui texture entry by ID: our IDs -> their entry copies (icons.c)
    # 4U's frenzy on GU monsters (frenzy.c; every one a no-op for a monster without a frenzy state)
    ('frenzy_frame', 0xADB3C),     # uEnemy update entry: timers, arming, the overcome request, the material animations
    ('frenzy_act', 0xA5CB0),       # 0xa5c40 before its slot-125 call: the frenzy start / overcome actions (MID_EXIT)
    ('frenzy_pick', 0x85A10),      # the AI selector's setAction of an EMC pick: a pending frenzy starts (+ nextact.c)
    ('frenzy_dev_wait', 0x841A0),  # the selector's op 0x2f after its think-wait store: an Apex Deviant's shorter wait
    ('frenzy_dev_idle', 0x846D4),  # the selector's `00 00 ff` idle pick before 0x76008: marked for an Apex Deviant
    ('frenzy_dev_tired', 0xBCFC0), # the tired gauge's gain: an Apex Deviant's slowed by level, none at EX
    ('frenzy_hit', 0x9D818),       # 0x9d6f8 after the hit's damage scaling: the overcome counter
    # just before the five calls of 0x9d6f8: the hit's source (other, monster, hunter shot, Palico, hunter melee)
    ('frenzy_hit_0', 0x171B68), ('frenzy_hit_1', 0x1733B0), ('frenzy_hit_2', 0x174200), ('frenzy_hit_3', 0x1752F8),
    ('frenzy_hit_4', 0x177778),
    ('frenzy_speed_act', 0x768F4),   # setAction 0x76154 past its slot-218 speed recomputes (0x7689c, 0x755b4): the speed factor
    ('frenzy_attack', 0x7DC98),    # attackEx after its attack-record copy: infection and power class
    ('frenzy_op80', 0xC9B58),      # EMC op 0x80 handler: the frenzy test
    ('frenzy_area_stay', 0xC992C), # the area-stay timer setter: 3600 f while frenzied or Apex
    ('frenzy_rage_gain', 0xBCC04), # the rage gauge's gain: x the species' factor while frenzied or Apex
    ('frenzy_look', 0xAE41C),      # the parts frame 0xae3e8 after its class (slot 132) and engine (0x6f5a4) parts states:
                                   # groups 50 / 51
    ('frenzy_pack_begin', 0xCB330), ('frenzy_pack', 0xCB954),        # action message pack / unpack: class block
    ('frenzy_unpack_begin', 0xCC154), ('frenzy_unpack', 0xCC830),    # byte 19 = the frenzy flags
    ('frenzy_aura', 0xA42C0),      # GU 0xa4274 past its gates: 4U's frenzy aura instead of GU's rage / tired posts (MID_EXIT)
    ('frenzy_dtor', 0xC9D98),      # uFestaEnemy dtor: the frenzy entry freed
    ('frenzy_tally', 0x3A6108),    # the quest's kill / capture report (= 4U 0x6aaaa8): a frenzied monster's crystal entry
    ('frenzy_crystal_group', 0x354484),  # break record group lookup (reward screen 0x3828e8): the crystal group
    ('frenzy_subq_init', 0x3AC044),  # objective init 0x3abc00 at its subquest state load: our subquest type active
    ('frenzy_notice', 0x4E4EF4),   # sSoundControl's scan 0x4e4224 at a unit's first notice (r6 unit, r1 = &sting flag):
                                   # 4U's frenzy / Apex jingle 19 / 20 instead of GU's sting (frenzy.c)
    ('frenzy_wait_find', 0x4E539C),   # sSoundControl's state machine 0x4e51c8 storing a notice's wait (r1, r4 = ctl):
    ('frenzy_wait_fight', 0x4E5520),  # state 1 / 4, 4U's waits where 4U's jingle replaced GU's sting (frenzy.c)
    # Apex (frenzy.c header: Apex)
    ('frenzy_op91', 0x852BC),      # EMC dispatcher 0x82f80's op 0x91 case: 4U's Apex test for an Apex state (MID_EXIT)
    ('frenzy_bounce_b', 0x17836C), # blade hit class (0x178030) after its +10 & 0x2000 load: Apex hardness (MID_EXIT)
    ('frenzy_bounce_g', 0x174AE0), # gunner hit class (0x1748a8), the same (MID_EXIT)
    ('frenzy_mindseye', 0x2A8844), # bounce check 0x2a87a8 before its Mind's Eye block: the Apex bounce mark (MID_EXIT)
    # GU's variant-3 Apex gates: the full ID's variant (MID_EXIT into each variant-3 path)
    ('frenzy_gate_1', 0xDE57DC), ('frenzy_gate_2', 0xDEFD1C), ('frenzy_gate_3', 0xE82200),
    ('frenzy_gate_4', 0xF7CCF8), ('frenzy_gate_5', 0xF7DFC8), ('frenzy_gate_6', 0xF8AF48),
    ('frenzy_gate_7', 0xFDDDF8), ('frenzy_gate_8', 0xFE1158), ('frenzy_gate_9', 0xFEBCCC),
    ('frenzy_tigrex_look', 0xE2557C),  # GU Tigrex's variant-0 parts states after their rageOn: 4U's rage look while
                                       # frenzied or Apex (frenzy.c)
    # 4U's Wystones (wystone.c)
    ('wystone_brace', 0x1793F8),   # hunter damage-taken calc 0x178b00 at its float -> int: Brace x0.75, Element malus
    ('wystone_sharp', 0x178418),   # blade hit helper 0x178030 before its sharpness change: Force malus (r6 x2)
    ('wystone_shot', 0x3016F0),    # a shot's round / coating use (player, item, count): Force malus (count x2)
    ('wystone_blight', 0x2F37F0),  # blight apply 0x2f331c's shared exit: Element malus (blight timers x1.25)
    ('wystone_heal', 0x2A4804),    # heal with recovery skills (player, amount): Brace malus on item heals
    ('wystone_arts', 0x2A2720),    # Hunter Arts gauge add (player, points): Focus x1.5
    ('wystone_stamina', 0x2A3E50), # every stamina change (player, flag, s0): Focus recovery, Impact costs
    ('wystone_guard', 0x2A5EBC),   # guard stamina cost (player, r1, s0): Bulwark x0.5
    ('wystone_part', 0x9D800),     # part damage add 0x9d6f8 at its float value: Breaker x1.3
    ('wystone_ko', 0x9DB54),       # monster stun add (monster, part, _, value): Impact x1.5
    ('wystone_exhaust', 0x9DBE4),  # monster exhaust add 0x9dbcc at its add (r3 = value): Impact x1.5
    ('wystone_mount', 0x9DBF8),    # monster mount build-up (monster, hit, value, hunter): Rider x1.5
    ('wystone_ride', 0x2F6778),    # the hunter's ride gauge add (player, points): Rider x1.5
    ('wystone_dodge', 0x2A69CC),   # dodge invulnerability 0x2a6844 before its store: Evade x1.5, Bulwark x0.5
    ('wystone_roll', 0x2CFA6C),    # plain roll's Evade Distance test: Evade pushes on (MID_EXIT)
    ('wystone_react', 0x2F22E8),   # hunter damage action (player, angle, motions): Bulwark one level lower
    ('wystone_guard_lv', 0x2F0828),  # guard knockback level r8 before vt+0x58c: Bulwark one lower
    ('wystone_ailment', 0x2F38F8), # hunter ailment apply (player): Status malus, poison / paralysis / sleep x1.5
    ('wystone_stun', 0x2BD1F8),    # hunter stun action's Double Stun answer: Rider malus
    ('wystone_whet_jump', 0x2D6700),  # Whetstone action 0x2d6634 step 1: a stone's use takes the frame-96 jump (MID_EXIT)
    ('wystone_whet_use', 0x2D67A8),   # its frame 260 past the 0x3a5ed0 test: the stone activates (MID_EXIT)
    ('wystone_whet_se', 0x2D68CC),    # its frame 274: no weapon sound for a stone (4U plays none there) (MID_EXIT)
    ('wystone_dmg_m', 0x1774F8),   # hunter melee handler 0x176ad0 at raw + element: Force / Element / Drive, Apex rule
    ('wystone_dmg_s', 0x173F9C),   # hunter shot handler 0x173a24, the same
    ('wystone_status', 0x9D8C0),   # monster status add 0x9d8b4 (vt+0x40c): none on an Apex hit without Element (MID_EXIT)
    # the Wystone selection in the Item Box menu (wystone_ui.c)
    ('gui_new', 0xB7F218),         # rGUI factory 0xb7f1d4's vptr store: a vtable copy whose fixup slot 16 gives
                                   # menu_left its tenth row and line first (raw file), then runs GU's
    ('wui_init', 0x5C1D7C),        # cUIOLeftMenu init at its list descriptor: ten rows for a patched GUI
    ('wui_menu_setup', 0x5C3FAC),  # cUIOLeftMenu setup (r1 type, r2 entries): our entry, GU's 8 lines, our tenth line
    ('wui_count', 0x7145D4),       # the box's top cursor setup 0x714598 (r5 GU's entry count): one more entry
    ('wui_entry', 0x714040),       # the box's cursor row -> +0x70: the entry (ours 9, GU's 6..8 on rows 7..9)
    ('wui_restore_a', 0x713BE8),   # the box setup's row from +0x70: the entry's row (MID_EXIT)
    ('wui_restore_b', 0x7145DC),   # 0x714598's row from +0x70, the same (MID_EXIT)
    ('wui_grey', 0x713CAC),        # the box setup's greyed rows: GU's rows 6..8 one lower (MID_EXIT)
    ('wui_row', 0x5C20F8),         # the menu's row loop past each row's text: our row, GU's lower rows, the tenth row
    ('wui_subtext', 0x5C25CC),     # the menu's sub-list texts done: our two slot rows / the picker's cells
    ('wui_subpos', 0x5C2640),      # the sub window's PosY: the picker's six rows higher
    ('wui_open', 0x71416C),        # the box's confirm (r5 the entry): ours opens its sub-list (MID_EXIT)
    ('wui_sub', 0x7140FC),         # the box's state 3 before its case switch: our sub-list's update
    # the chosen Wystones at the end of the item bar (wystone.c "The item bar")
    ('wyb_classify', 0x2F80F8),    # item-use classifier vt+0x5b8 entry: a stone -> the Whetstone's action 90 when ready
    ('wyb_slot', 0x287FEC),        # the local player's slot by index (entry): our indices 50 / 51 -> our slot
    ('wyb_sel', 0x650F04),         # the bar selector vt39's slot call: our indices -> our slot (MID_EXIT)
    ('wyb_hud', 0x60F34C),         # the HUD's slot call, the same (MID_EXIT)
    ('wyb_form', 0x563290),        # cUIOFormItemWindow's slot call, the same (MID_EXIT)
    ('wyb_next', 0x19BFCC),        # the bar's step (mgr, index, back): the stones between GU's entries before 40 and 40
    ('wyb_window', 0x562F34),      # quest item window vt19 past its 0x54e96c calls: the stones' states, the bar's frame
    ('wyb_near', 0x650FAC),        # vt39's neighbour slot call: our indices -> our slot (MID_EXIT; GU reads it unchecked)
    ('wyb_form_near', 0x563350),   # cUIOFormItemWindow's neighbour slot call, the same (MID_EXIT)
]
# weapon / sharpness table load exits (gear.c GEAR_HOOK wrappers, out/gear_hooks.inc), "name 0xSITE", written by
# monsters/gogmazios/tools/gear_weapons_em089.py (gu_class finds and checks each class's site)
_GEAR_HOOKS = os.path.join(HERE, 'gear_hooks.txt')
if os.path.exists(_GEAR_HOOKS):
    HOOKS += [(l.split()[0], int(l.split()[1], 16)) for l in open(_GEAR_HOOKS) if l.strip()]
# hooks whose C function always returns nonzero: the hooked function is replaced, its first two instructions
# are never replayed (0x55bda4 is `mov r0, r1; b 0x50b64`: the branch cannot be displaced)
REPLACE_HOOKS = {'name_index', 'item_box_sort', 'item_box_total', 'equip_box_empty', 'equip_box_first_empty'}
# mid-function hooks whose C function may return nonzero: the trampoline then jumps to this main offset (a point of
# the same function, same stack frame) instead of returning to the caller. Third-party Forge plugins check the first
# 0x20 bytes of the GU functions they hook against v1.4 (Key Quest Markers: 0x3b2174, 0xa4faf0; issue #10), so a hook
# of ours on a function a plugin also hooks sits past those bytes.
MID_EXIT = {
    'quest_unlocked': 0x3B219C,  # ldrb r0, [sp, #7]: returns the result byte quest_unlocked_c wrote
    'alchemy_skip': 0x6E1324,    # add r5, r5, #1: the loop's next entry (none left: r5 = the size - 1)
    'quest_award_dup': 0x3B9770, # no later twin: the entry counts (GU's walk skipped)
    'tex_bind': 0xA4FB34,        # pop {r4, pc}: the bind is skipped, the sprite keeps its texture
    'notes_new_clear': 0x5B0AF4, # cmp r5, #7: the NEW mark of an entry past the save map is not written
    'notes_em_unlocked': 0x524794,  # bx lr: returns the r0 notes_em_unlocked_c wrote
    'b0gate': 0x7016C,           # mov r0, #0; return: the PSL slot posts nothing (GU's own no-post path)
    'em005_01_laser': 0xD2DFE8,  # b 0xd2e03c: GU's laser shell not posted (4U's capsule instead, em005_01_shell016.c)
    # apex_orbs.c: past GU's orb post f03708 (kind 0) when Apex Zinogre posts 4U's kind 5 instead
    'em057_01_volley1': 0xEFAA94, 'em057_01_volley2': 0xEFAADC,
    'apex_zinogre_shot1': 0xF00D78, 'apex_zinogre_shot2': 0xF00E68,
    'intruder_came': 0x3A1814,   # ldrb r0, [r8, #0x55]: GU's intruder count skipped, the second intruder armed
    # seltas_shots.c: past GU's variant test (`cmp r0, #0; bne` skip) to its post, for the Desert Seltas / Queen
    'seltas_shot_a': 0xFD5328, 'seltas_shot_b': 0xFD613C, 'seltas_shot_c': 0xFD7F40, 'seltas_shot_d': 0xFD824C,
    'seltas_shot_e': 0xFD86F0, 'seltas_shot_q': 0xF987E0,
    'seltas_mark': 0x4E4B20,     # seltas.c: past sSoundControl's clear of the unit's announce mark (it stays set)
    'stage_bit26': 0xA6FD0,         # a6d28's slot-184 "1" path: the contact's attribute bit 26 decides (4U 0x943c50)
    'stage_noclimb_wall': 0xA6FF4,  # a6d28's "no match" path (r9 = 1 from a6f90): the contact is not taken
    # em013_06_alias.c: variant 1's branch for variant 6
    'em013_06_preload': 0xD8E3FC,  # slot 86: rows 134..137 preloaded
    'em013_06_flags': 0xD8E108,    # slot 79: this+0x13f4 |= 0x38000
    'em013_06_shot_d': 0xD898F8,   # 0xd8775c: variant 1's post
    'em003_01_cond3': 0xD223C8,    # em003_01.c: slot 133 d221ec's stage-254 branch (`mov r0, #2`: area 2's threshold)
    'em003_01_entry': 0xD136D8,    # em003_01.c: slot 137 d1360c's path for any other stage (`movw r0, #0x1428`)
    'em009_01_cond0': 0xD56C50,    # em009_01.c: slot 133 d569b8's return (`uxtb r0, r0`, frame pop) with 4U's answer
    'em009_01_light': 0xD61628,    # em009_01.c: slot 132 past its countdown 0x72128 (`mov r0, r4`: GU's parts states)
    # bgm.c: the selector call skipped, the caller's next instruction kept
    'frenzy_act': 0xA5CC0,       # frenzy.c: past the slot-125 call, our action ran instead
    'frenzy_aura': 0xA440C,      # frenzy.c: 0xa4274's pop, GU's rage / tired posts skipped while frenzied
    'frenzy_op91': 0x855A0,      # frenzy.c: the dispatcher's advance (r0 = 0: the Apex block's body runs)
    # wystone.c
    'wystone_whet_jump': 0x2D674C, # the frame-96 -> 238 jump
    'wystone_whet_use': 0x2D68B8,  # past the item use, sharpness and Protective Polish
    'wystone_whet_se': 0x2D69B4,   # past the frame-274 sound: the motion end test
    'wystone_status': 0x9DB10,     # 0x9d8b4's epilogue: no status added
    'wystone_roll': 0x2CFABC,      # the plain roll's Evade Distance branch
    'wui_open': 0x714298,          # wystone_ui.c: the frame's end past the cases (0x713db8's common tail)
    'wui_restore_a': 0x713BF0, 'wui_restore_b': 0x7145E4,   # wystone_ui.c: past GU's two loads of +0x13a / +0x70
    'wui_grey': 0x713CB4,          # wystone_ui.c: past GU's last two greyed-row stores (done in C)
    'wyb_sel': 0x650F08, 'wyb_hud': 0x60F350, 'wyb_form': 0x563294,   # wystone.c: past the slot call, r0 = our slot
    'wyb_near': 0x650FB0, 'wyb_form_near': 0x563354,
    'frenzy_bounce_b': 0x178374, # frenzy.c: movne r10, r9 with the trampoline's NE flags: hit class 0 (bounce)
    'frenzy_bounce_g': 0x174AE8, # frenzy.c: movne r0, #0, the same
    'frenzy_mindseye': 0x2A8890, # frenzy.c: past the Mind's Eye block, the class (r6) kept at 0
    'frenzy_gate_1': 0xDE577C, 'frenzy_gate_2': 0xDEFD28, 'frenzy_gate_3': 0xE8220C,   # frenzy.c: the gates'
    'frenzy_gate_4': 0xF7CD04, 'frenzy_gate_5': 0xF7DFD4, 'frenzy_gate_6': 0xF8AF54,   # variant-3 paths
    'frenzy_gate_7': 0xFDDE04, 'frenzy_gate_8': 0xFE1164, 'frenzy_gate_9': 0xFEBCD8,
    'apex_gravios_s123': 0xD317E8, 'apex_gravios_s124': 0xD31818,   # apex_alias.c: Gravios' (ID 5) tail call
    'bgm_select_a': 0x4DE1C0, 'bgm_select_b': 0x4E4528, 'bgm_select_c': 0x4E5680, 'bgm_select_d': 0x4E5B04,
}
# GU code that third-party Forge plugins check against v1.4 before hooking it (each plugin's table of main address +
# v1.4 bytes, read with tools/plugin_sigs.py); a plugin whose check fails installs nothing. main() refuses a hook
# site, and the IPS writer any patched byte, inside these ranges. {main offset: bytes checked from it}
PLUGIN_CHECKED = {
    # Key Quest Markers r18 (issue #10): 0x20 bytes
    **{f: 0x20 for f in (
        0x3B1A18, 0x3B1D70, 0x3B2174, 0x3B57D0, 0x50CBD0, 0x523DA4, 0x540C08, 0x540C38, 0x5456E4, 0x546F28,
        0x54AF8C, 0x54D030, 0x616CB0, 0x7AA47C, 0x7AEF68, 0xA38B58, 0xA38FFC, 0xA47950, 0xA47A04, 0xA47A94,
        0xA47D2C, 0xA4844C, 0xA48668, 0xA494A0, 0xA4964C, 0xA4A9F4, 0xA4AA24, 0xA4AA5C, 0xA4AA94, 0xA4AAC8,
        0xA4AAFC, 0xA4D0D8, 0xA4DC24, 0xA4DC54, 0xA4DCA0, 0xA4E0B8, 0xA4F60C, 0xA4F6A4, 0xA4F77C, 0xA4FA5C,
        0xA4FAF0, 0xA4FB58, 0xA53324, 0xA53348, 0xA5350C, 0xA53528, 0xA53AA8, 0xA56AB8)},
    # Damage Numbers r36 (issue #13): 0x40 bytes; 0x172E52C = main's build-id note
    **{f: 0x40 for f in (
        0x09978C, 0x09D6F8, 0x0A2664, 0x0AAC54, 0x16DC6C, 0x16DD7C, 0x170968, 0x178660, 0x276278, 0x285C6C,
        0x2A87A8, 0x885844, 0xB8909C, 0xBC0B74, 0x172E52C)},
    # FFXIVGenU 1.0.0 (issue #57): an FNV-1a hash of 0x4ec bytes of the battle theme selector, no byte table (so
    # tools/plugin_sigs.py does not see it); Forge copies the first two words of a hooked function unrelocated
    0x4E60D4: 0x4EC,
    # Switch Axe Amped 2.0.4 (issue #70): sa_amped, action_ext, art_ext, table_ext, 0x10 bytes each. Left out:
    # 0x09D6F8 / 0x523DA4 (wider above) and table_ext's 0x152960 (our file_id hook, which table_ext loads with)
    **{f: 0x10 for f in (
        0x00D4768, 0x00D47A4, 0x00D47D0, 0x00D75FC, 0x00E7A6C, 0x0129958, 0x01722C0, 0x017240C, 0x0176AD0,
        0x017885C, 0x0244F14, 0x0270D98, 0x02731B4, 0x0277848, 0x0277888, 0x027F728, 0x0281998, 0x0281C30, 0x0282870,
        0x0282FD8, 0x02831E0, 0x0285FB4, 0x02864C4, 0x02878A0, 0x02A25A8, 0x02AB670, 0x02ACB60, 0x02B4E94, 0x02B6E94,
        0x02B7240, 0x02B8178, 0x02E9B7C, 0x02E9C50, 0x02EE508, 0x02F2BA0, 0x02F4B20, 0x0322FD4, 0x0324ACC, 0x038DDF4,
        0x049AE60, 0x04A1E50, 0x04CBA10, 0x04CBA4C, 0x04CBA78, 0x04CBF60, 0x04CC3FC, 0x04CC438, 0x04CC464, 0x04CCC10,
        0x04CD4E0, 0x04CD51C, 0x04CD548, 0x04CDA28, 0x04CE484, 0x04CE950, 0x04CEE28, 0x04CF2D0, 0x04D5E14, 0x04D9BEC,
        0x04EB540, 0x04EEAA4, 0x0523030, 0x0524040, 0x0548B7C, 0x05490FC, 0x054A57C, 0x054AAE4, 0x0638424,
        0x064AF2C, 0x0712204, 0x0887660, 0x0B49E78, 0x0B7F988, 0x0B839A8, 0x0BCAD18, 0x11A03A8, 0x11A72BC, 0x11A75F8,
        0x11A7968, 0x11A7A8C, 0x11A8BBC, 0x11A8BFC, 0x11A8E00, 0x11A9034, 0x11A9680, 0x11A96EC)},
}


def plugin_checked(site, size):
    """the PLUGIN_CHECKED function whose checked bytes [site, site + size) overlaps, or None"""
    for f, n in PLUGIN_CHECKED.items():
        if site < f + n and f < site + size: return f
    return None

# Registry relocation (notes/registry.md): module copies of the per-index tables with one entry per ported monster
# (indexes 137.., allocations.toml), and the code that addresses them repointed.
# (symbol, main address, entries, entry size, pointers?)
REG_TABLES = [
    ('reg_pairs', 0x1597EA4, 137, 8, False),   # (id, index) pairs, + one pair per monster + sentinel
    ('reg_dti', 0x1731E2C, 137, 4, True),      # class DTI per index
    ('reg_cro', 0x1732050, 137, 4, True),      # "roEmNNN.cro" names
    ('reg_files', 0x1732A68, 137, 4, True),    # 0xCC-byte file manifests (users go through GOT 0x1839618)
    ('reg_flags', 0x159F4DC, 137, 4, False),   # attribute bits
    ('reg_icon', 0x162E7F8, 137, 4, False),    # UI icon/name index
    ('reg_u16', 0x159FB3A, 138, 2, False),     # read at [index + 1]
    ('reg_mapicon', 0x1635354, 89, 4, False),  # map icon size class by EM NUMBER (0..88), via data word 0x183fff0
]
# per monster (allocations.toml): mapicon_class = map icon size class of a NEW em number (Gogmazios 18, as Kushala /
# Chameleos / Teostra / Fatalis, notes/api-map.md); ui_icon = UI icon index: atlas = i / 98 (HD_cmn_micon00/01,
# then ours from 196: icons.c, tools/ui_icons.py), cell = i % 98 in 7 columns (0x56ef50, 0x560918 kind 3)
# (literal address, address of the pc-relative add/ldr using it, table symbol)
LIT_PATCHES = [
    (0x50BD0, 0x50B74, 'reg_pairs'), (0x50BD4, 0x50B78, 'reg_pairs'), (0x50BD8, 0x50BB8, 'reg_pairs'),
    (0x50C50, 0x50BE8, 'reg_pairs'), (0x50C54, 0x50BF0, 'reg_pairs'), (0x50C58, 0x50C34, 'reg_pairs'),
    (0x4ECE8, 0x4EBFC, 'reg_dti'),
    (0x4ED44, 0x4ED34, 'reg_cro'), (0x4ED94, 0x4ED6C, 'reg_cro'), (0x4EDE4, 0x4EDC0, 'reg_cro'),
    (0x4EE38, 0x4EE10, 'reg_cro'),
    (0x6B43C, 0x6B430, 'reg_flags'),
    (0x560CC0, 0x560CB4, 'reg_icon'),
    (0xACBA8, 0xACB38, 'reg_u16'),
    (0x55511C, 0x554DBC, 'notes_unlock'),     # Hunter's Notes unlock conditions (notes.c)
    (0x5B0CE4, 0x5B0B98, 'notes_order'),      # Hunter's Notes display order
]
# Hunter's Notes tables copied with entry 123 in notes_em089.inc (notes_em089.py): main address per symbol
NOTES_TABLES = {'notes_unlock': 0x162D1F8, 'notes_order': 0x1631EF4}
# entry counts after the ported monsters (allocations.toml: registry indexes from 137, Notes entries from 123)
REG_COUNT = 137 + len(alloc.monsters())
NOTES_COUNT = 123 + sum('notes_entry' in m for m in alloc.monsters())
# 0x55FF3C: entry 0, then pairs (i + 1, i + 2) until i == bound, so entries 0..bound and the bound must be even:
# GU 123 entries -> 122; an even count -> the count (entries 0..count: the last is the padding record notes.c keeps)
NOTES_PAIR_BOUND = NOTES_COUNT - NOTES_COUNT % 2
# the two talk loops write and test the save map S+0x35b0 (128 bits, S+0x35c0 follows): entries past it have no bit
NOTES_SAVE_COUNT = min(NOTES_COUNT, 128)


def cmp_imm(word, imm):
    """the same `cmp rN, #imm` with another 8-bit immediate"""
    assert (word & 0xFFF0FF00) == 0xE3500000 and imm < 256, hex(word)
    return (word & ~0xFF) | imm


WORD_PATCHES = [
    (0x50B94, 0xE3530089, cmp_imm(0xE3530089, REG_COUNT)),    # id -> index search: cmp r3, #137 -> #REG_COUNT
    (0x50C10, 0xE3510089, cmp_imm(0xE3510089, REG_COUNT)),    # index -> id search: cmp r1, #137 -> #REG_COUNT
    # Hunter's Notes list loops, 123 -> NOTES_COUNT entries (notes.c)
    (0x24588C, 0xE354007B, cmp_imm(0xE354007B, NOTES_SAVE_COUNT)),  # talk condition 44: an entry is due
    (0x247B2C, 0xE354007B, cmp_imm(0xE354007B, NOTES_SAVE_COUNT)),  # talk action 6: unlock every due entry
    (0x5246BC, 0xE352007B, cmp_imm(0xE352007B, NOTES_COUNT)),  # em ID -> unlocked? (unrolled by 2: an even count reads the padding)
    (0x524750, 0xE35C007B, cmp_imm(0xE35C007B, NOTES_COUNT)),  # em ID -> unlocked? (0x524728, same shape)
    (0x55FF3C, 0xE352007A, cmp_imm(0xE352007A, NOTES_PAIR_BOUND)),  # count by type (unrolled by two, see above)
    (0x55FF84, 0xE35E007B, cmp_imm(0xE35E007B, NOTES_COUNT)),  # n-th entry of a type
    (0x5B0CB8, 0xE355007B, cmp_imm(0xE355007B, NOTES_COUNT)),  # list screen: visible entries in display order
    # sSoundControl's scan 0x4e4224: a 4U leftover stores entry state 6 instead of 5 at a notice when statusBit(0x20)
    # (Apex) holds, and only state 5 picks a battle theme: `bl 0xa1fc8` -> `mov r0, #0`, so an Apex (frenzy.c, the only
    # writer of that bit, S) gets its theme pick (frenzy_bgm)
    (0x4E44F4, 0xEBEEF6B3, 0xE3A00000),
    # GU's perception 0x7f0cc returns at once while statusBit(0xfd); 4U's (0x91f9f0) tests 0xdd, without the Apex bit
    # 0x20, so an Apex sees, hears and takes hits as any monster (GU never sets that bit: only frenzy.c's Apex)
    (0x7F29C, 0xE3A010FD, 0xE3A010DD),
]
# monsterName entries appended past GU's 268 (tools/alloc.py NAME_GU_COUNT, portdata.name_section: a TXTA append): the
# Notes detail page reads the list record's name entry (+0, a u32 GU fills with bytes 1..3 zero, C) as a byte, so an
# appended entry would name another monster there. Its three reads (each right after 0x5b0cf4, the shown entry's
# record) become word reads (bit 22 cleared: ldrb -> ldr, same registers and offset); GU's own records read the same.
if any(m.get('name_entry', 0) >= alloc.NAME_GU_COUNT for m in alloc.monsters()):
    WORD_PATCHES += [(s, w, w & ~(1 << 22)) for s, w in (   # each feeds 0x55bc4c(text, 3 = monsterName, entry)
        (0x5B21CC, 0xE5D06000),    # ldrb r6, [r0] (used at 0x5b2258)
        (0x5B2298, 0xE5D02000),    # ldrb r2, [r0]: the page's other two branches
        (0x5B230C, 0xE5D02000))]   # ldrb r2, [r0]


def arm_imm(word, v):
    """the same ARM data-processing instruction (mov / cmp, any condition) with the modified immediate v"""
    for rot in range(16):
        imm8 = ((v << 2 * rot) | (v >> (32 - 2 * rot))) & 0xFFFFFFFF if rot else v
        if imm8 < 256: return (word & ~0xFFF) | rot << 8 | imm8
    raise ValueError('%#x is no ARM immediate' % v)


def movw_imm(word, v):
    """the same movw with the 16-bit immediate v"""
    return (word & 0xFFF0F000) | (v >> 12) << 16 | (v & 0xFFF)


# Quest board manager L (loaded quests and star boards; a helper's trace 2026-11-22, C, notes of
# monsters/g_crimson_fatalis/notes/plan.md 12): GU loads at most 864 quests in a hub (L+0x24, a heap array of
# resource pointers, past it the loader stops silently) and puts at most 99 on a star board (18 boards of 99 u32 IDs
# in one heap block at L+0x34, u16 counts; board_put returns silently past 99: G★4 held 98 with our quests). Both
# raised for the ports' quests, every site of a bound together (a partial patch overruns the heap); the counts and
# the board list UI are u16 (S), nothing else sized by them.
QUEST_LOAD_MAX = 1280           # GU 864; each loaded questData stays resident, so not more than needed (G); 1024 until
                                # core 3.2.0 (the hub loaded 893 in playtest 2, 2026-11-30)
BOARD_QUEST_MAX = 255           # GU 99 per star board
BOARD_COUNT = 18                # boards in L+0x34's block (allocated in 0x3ba8fc)
QUEST_LIMIT_SITES = [           # (site, GU word, GU value, our value, encoder)
    (0x3B7D58, 0xE3A01D36, 864 * 4, QUEST_LOAD_MAX * 4, arm_imm),     # 0x3b7cf8: mov r1, #0xd80 (array size)
    (0x3B7D64, 0xE3A01D36, 864 * 4, QUEST_LOAD_MAX * 4, arm_imm),     # its clear
    (0x3B7E70, 0xE3500E36, 864, QUEST_LOAD_MAX, arm_imm),             # loader 0x3b7de8: done at the cap
    (0x3B7F84, 0xE3500E36, 864, QUEST_LOAD_MAX, arm_imm),             # loader: continue while below it
    (0x3B6300, 0xE3550E36, 864, QUEST_LOAD_MAX, arm_imm),             # free-all loop 0x3b62d8
    (0x3B65F0, 0xE3500E36, 864, QUEST_LOAD_MAX, arm_imm),             # incremental release 0x3b651c
    (0x3B659C, 0xE351001A, 864 // 32 - 1, QUEST_LOAD_MAX // 32 - 1, arm_imm),   # its resume check (idx >> 5)
    (0x3BA988, 0xE3011BD8, BOARD_COUNT * 99 * 4, BOARD_COUNT * BOARD_QUEST_MAX * 4, movw_imm),   # 0x3ba8fc: block
    (0x3BA994, 0xE3011BD8, BOARD_COUNT * 99 * 4, BOARD_COUNT * BOARD_QUEST_MAX * 4, movw_imm),   # its clear
    (0x3BC9C8, 0xA3A00F63, 99 * 4, BOARD_QUEST_MAX * 4, arm_imm),     # board getter 0x3bc96c: board stride
] + [(s, w, 99 * 4, BOARD_QUEST_MAX * 4, arm_imm)                     # board_put 0x3bb318: the stride per path
     for s, w in ((0x3BB3CC, 0xE3A02F63), (0x3BB4E4, 0xE3A02F63), (0x3BB5C4, 0xE3A03F63), (0x3BB788, 0xE3A03F63),
                  (0x3BB848, 0xE3A02F63))] + \
    [(s, w, 98, BOARD_QUEST_MAX - 1, arm_imm)                          # board_put: count > 98 -> not put
     for s, w in ((0x3BB3E0, 0xE3510062), (0x3BB4FC, 0xE3520062), (0x3BB5DC, 0xE3520062), (0x3BB7A0, 0xE3520062),
                  (0x3BB860, 0xE3520062))]
for _s, _w, _gu, _ours, _enc in QUEST_LIMIT_SITES:
    assert _enc(_w, _gu) == _w, 'quest limit site %x: GU word does not hold %#x' % (_s, _gu)
    WORD_PATCHES.append((_s, _w, _enc(_w, _ours)))

# Items appended past GU's 2991 (allocations.toml [monster.append] items; notes/items-append.md): the code that bounds
# item IDs by the count is raised by the appended count, the per-item heap buffer grows with it, the item box sort and
# the items-obtained set / clear / test are replaced (items.c: IDs from 3008 use a reserved save block). Nothing
# changes without them.
ITEMS_APPENDED = alloc.item_count() - alloc.GU_ITEMS
ITEM_BOUND_SITES = [            # movw rX, #0xbad / #0xbae / #0xbaf: `id - 1 <= 2989` checks and one loop over all IDs
    0x6F3DF8, 0x6F90F4, 0x6FA504, 0x6FA7EC, 0x6FBA28, 0x6FCEBC, 0x6FCF98, 0x6FCFB0, 0x6FD020, 0x6FD0E0, 0x6FD19C,
    0x7054E8, 0x709438, 0x7094EC, 0x7094F4, 0x72F2B0, 0x72F890, 0x72FA24, 0x72FBF4, 0x744394, 0x78D9E4,
    0x383F14, 0x383F38, 0x383F78, 0x383F88, 0x383F9C, 0x383FD8]    # 0x3839bc: per-item byte buffer (size, count)
if ITEMS_APPENDED:
    HOOKS += [('obtained_set', 0x1943D4), ('obtained_clear', 0x194408), ('obtained_test', 0x19443C)]
    REPLACE_HOOKS |= {'obtained_set', 'obtained_clear', 'obtained_test'}
if 'EM089_DMG_RECV_DIAG' in os.environ.get('GOG_DEFINES', '').split():   # diagnostic: monster damage receiver
    HOOKS += [('dmg_recv', 0x9D6F8)]   # (monster, part, damage, kind) log (em089_diag.c). Its entry is checked by
    PLUGIN_CHECKED.pop(0x9D6F8)        # Damage Numbers: test builds only (that plugin then installs nothing)
if 'MOTION_GUARD' in os.environ.get('GOG_DEFINES', '').split():   # diagnostic: material animation index past its set
    HOOKS += [('motion_guard', 0x88F4A8)]                               # (main.c)
    MID_EXIT['motion_guard'] = 0x88F4D4  # add r7, r7, #1: the update loop's next material, this one not evaluated
if 'TEST_HEAP_LOG' in os.environ.get('GOG_DEFINES', '').split():   # test: the low-water mark of sEquipBox's heap
    HOOKS += [('heap_alloc', 0x7BC00C)]                               # MtScalableAllocator's allocation (equipbox.c)
if 'TEST_QUEST_RANK' in os.environ.get('GOG_DEFINES', ''):   # test: Stygian's quests at that rank (em057_01_ai.c)
    HOOKS += [('em057_01_rank', 0x3A8D68)]                   # GU quest rank getter (4U 0x69ae70)
# test TEST_NEXT_ACTION (the AI's next pick from tools/nextact.py): its nextact_pick_c runs from frenzy_pick's hook on
# the same site (0x85a10, frenzy.c)
# test TEST_BOX_FILL (itembox.c): every empty Item Box slot up to the character's slot count gets 99 of a vanilla item
# test TEST_EQUIP_FILL (equipbox.c): every empty Equipment Box entry below the size gets a copy of the box's first piece;
# test TEST_EQUIP_GATE_OFF (savefile.c): no probe, 2000 entries as on a Switch

# The Item Box at 4600 slots (notes/item-box.md): sItemBox grows in place. The box ({u16 id, s16 count} from +0x1a)
# runs over GU's sorted copy to +0x47fa, the menus' per-slot flags move into the sort's old scratch (+0x47fa, 4600
# bytes), the sorted copy goes to a new tail at +0x72e4 (the object 0x72e4 -> 0xbac4). GU's own methods keep every
# rule of theirs (stacks of 99): only their slot formula is doubled (2000 + 600 per upgrade + 400 per flag) and the
# fixed 2300 bounds become 4600. GU's save keeps slots 0..2299 (its 2300-slot loader / saver unchanged); slots 2300..
# go to the mod's file (savefile.c, itembox.c). Every word is asserted against GU's.
ITEM_BOX_SLOTS = 4600
ITEM_BOX_WORDS = [              # (site, GU word, our movw immediate)
    (0x198BD4, 0xE30712E4, 0xBAC4),    # newInstance 0x198bb0: alloc(0x72e4)
    (0x3D925C, 0xE30702E4, 0xBAC4),    # the boot's creation (alloc 0x198c34, ctor 0x198c70): alloc(0x72e4)
    (0x19B478, 0xE30732E4, 0xBAC4),    # the dti record's class size
    (0x198C18, 0xE3001FF4, 0x57D4),    # ctor 0x198bb0's clear of +0x62f0.. (0xff4): to the new end
    (0x198CB0, 0xE3001FF4, 0x57D4),    # ctor 0x198c70's, the same
    (0x5B807C, 0xE302240A, 0x72E4),    # sorted copy: cUIOItemBox 0x5b8014's page-0 draw
    (0x199D84, 0xE302040A, 0x72E4),    # sorted copy: 0x199d6c copies it back to the box
    (0x3E8A10, 0xE30018FC, ITEM_BOX_SLOTS),   # 0x3e8254's strip loop over the box
    (0x198F44, 0xE3022406, 0x1A + 4 * (ITEM_BOX_SLOTS - 1)),   # 0x198f44 (last slot of an ID): from the last slot
    (0x198F48, 0xE300C8FB, ITEM_BOX_SLOTS - 1),
    (0x198F4C, 0xE30038FD, ITEM_BOX_SLOTS + 1),
    (0x198FA0, 0xE300C8FC, ITEM_BOX_SLOTS),   # 0x198f90 (first slot of an ID)
    (0x198FEC, 0xE3022408, 0x1C + 4 * (ITEM_BOX_SLOTS - 1)),   # 0x198fe8 (smallest stack of an ID)
    (0x198FFC, 0xE30028FC, ITEM_BOX_SLOTS),
] + [(a, w, 0x47FA) for a, w in (  # flags +0x59f2 -> +0x47fa: the menus and every flag method
    (0x5B8084, 0xE30539F2), (0x71BF8C, 0xE30539F2), (0x71C694, 0xE30539F2), (0x716A28, 0xE30529F2),
    (0x717388, 0xE30529F2), (0x19A4E0, 0xE30519F2), (0x199EEC, 0xE30509F2), (0x199F54, 0xE30509F2),
    (0x199FBC, 0xE30509F2), (0x19A11C, 0xE30519F2), (0x19A1F8, 0xE30509F2), (0x19A268, 0xE30509F2),
    (0x19A2E0, 0xE30509F2), (0x19A368, 0xE30509F2), (0x19A414, 0xE30509F2))
] + [(a, w, 4 * ITEM_BOX_SLOTS) for a, w in (   # whole-box copies 0x23f0 -> 0x47e0: 0x19a8d8, 0x19aa88, 0x19aab0, uUINyanjiro
    (0x19A8E4, 0xE30203F0), (0x19A8F4, 0xE30223F0), (0x19AA44, 0xE30223F0), (0x19AA90, 0xE30203F0),
    (0x19AA9C, 0xE30223F0), (0x19AAB4, 0xE30223F0),
    (0x667DD8, 0xE30213F0), (0x667DE8, 0xE30223F0), (0x667E0C, 0xE30213F0), (0x667E18, 0xE30223F0),
    (0x667EF4, 0xE30213F0), (0x667F04, 0xE30223F0), (0x667F28, 0xE30213F0), (0x667F34, 0xE30223F0),
    (0x667FA8, 0xE30223F0), (0x6684B4, 0xE30223F0), (0x66851C, 0xE30223F0), (0x6685D8, 0xE30223F0),
    (0x668654, 0xE30223F0), (0x6686E8, 0xE30223F0), (0x668A28, 0xE30223F0), (0x668C28, 0xE30223F0),
    (0x668C6C, 0xE30223F0), (0x668F20, 0xE30223F0), (0x668F88, 0xE30223F0), (0x6691E4, 0xE30223F0),
    (0x669234, 0xE30223F0), (0x66A254, 0xE30223F0), (0x66A278, 0xE30223F0))]
ITEM_BOX_METHODS = (0x198DA8, 0x19B394)   # sItemBox's methods: 0x198da8 .. the last loadout method's end
ITEM_BOX_SORT = (0x199AE4, 0x199D6C)      # GU's sort, replaced by items.c: its formula copies stay


def item_box_patches(img):
    """(site, old, new) words of the 4600-slot box: ITEM_BOX_WORDS, then each copy of the slot formula in the methods
    (`mov rX, #300` -> 600, `mov rX, #200` -> 400, `add r0, r0, #1000` -> 2000): 28 of each outside the sort"""
    word = lambda a: struct.unpack_from('<I', img, a)[0]
    out = []
    for site, w, imm in ITEM_BOX_WORDS:
        assert word(site) == w, 'item box word %x: %08x' % (site, word(site))
        out.append((site, w, movw_imm(w, imm)))
    found = {300: [], 200: [], 1000: []}
    for a in range(*ITEM_BOX_METHODS, 4):
        w = word(a)
        if ITEM_BOX_SORT[0] <= a < ITEM_BOX_SORT[1]: continue
        if w & 0xFFFF0FFF == 0xE3A00F4B: found[300].append((a, w, arm_imm(w, 600)))
        elif w & 0xFFFF0FFF == 0xE3A000C8: found[200].append((a, w, arm_imm(w, 400)))
        elif w == 0xE2800FFA: found[1000].append((a, w, arm_imm(w, 2000)))
    for v, sites in found.items():
        assert len(sites) == 28, 'item box formula: %d copies of %d' % (len(sites), v)
        out += sites
    return out


def movw_imm(word, imm):
    """the same `movw rD, #imm16` with another immediate"""
    assert (word & 0x0FF00000) == 0x03000000 and imm < 0x10000, hex(word)
    return (word & 0xFFF0F000) | (imm & 0xF000) << 4 | (imm & 0xFFF)

# The Equipment Box at 4000 entries (notes/equip-box.md "Built"): sEquipBox grows in place, 0x3fbf4 -> 0x73828 B. The
# hunter box A (+0x1c, 44 B per entry) runs to 4000 entries over its old neighbours, the Palico box B follows it
# (+0x157dc -> +0x2af9c), the list D (+0x35b7c, 8 B per entry) grows in place over the old F and E, My Sets, the
# Palico sets and the tail words stay, and the sort's copies C (44 B), the flags F (1 B) and E (8 B per entry) go to
# a new tail. GU's methods keep their rules: their hunter-box bounds of 2000 become 4000, their loader and saver keep
# 2000 (GU's file); their size stays GU's formula, which the size calls below change at run time only (the Switch
# keeps 2000 entries). Every word is asserted against GU's.
EQUIP_BOX_SIZE = 0x73828
EQUIP_BOX_PAIRS = [   # (site, second site, GU value, ours): one offset, count or size as movw / movt or add + add
    (0x140B20, 0x140B24, 0x3FBF4, 0x73828),   # 140afc
    (0x14134C, 0x141354, 0x157C0, 0x2AF80), (0x14137C, 0x141384, 0x157DC, 0x2AF9C),
    (0x14139C, 0x1413A0, 0x203BC, 0x3FBF4), (0x1413FC, 0x14140C, 0x3A1D4, 0x6BB30),   # 14133c
    (0x1414A0, 0x1414A8, 0x35B50, 0x6AB48), (0x1414A4, 0x1414AC, 0xFFFEA840, 0xFFFD5080),
    (0x1414E4, 0x1414EC, 0x20390, 0x35B50), (0x141500, 0x14150C, 0xFFFEA840, 0xFFFD5080),
    (0x141504, 0x141510, 0x157B0, 0x2AF70),   # 141494
    (0x141548, 0x141550, 0x35B50, 0x6AB48), (0x14154C, 0x141554, 0xFFFEA840, 0xFFFD5080),
    (0x141590, 0x141598, 0x20390, 0x35B50), (0x1415AC, 0x1415B0, 0x157B0, 0x2AF70),   # 14153c
    (0x141714, 0x141720, 0x157E0, 0x2AFA0), (0x141814, 0x14181C, 0x157DC, 0x2AF9C),
    (0x141834, 0x141844, 0x3A1D4, 0x6BB30), (0x141868, 0x141874, 0x203BC, 0x3FBF4),   # 141600
    (0x1419E4, 0x1419E8, 0x157DC, 0x2AF9C),   # 141944
    (0x141A94, 0x141A98, 0x157DC, 0x2AF9C),   # 141a00
    (0x141D54, 0x141D5C, 0x157DC, 0x2AF9C), (0x141D74, 0x141D84, 0x3A1D4, 0x6BB30),
    (0x141DA8, 0x141DB8, 0x203BC, 0x3FBF4),   # 141d30
    (0x141EF4, 0x141EFC, 0x203BC, 0x3FBF4), (0x141F30, 0x141F40, 0x157E0, 0x2AFA0),
    (0x141FAC, 0x141FB0, 0x157DC, 0x2AF9C), (0x1420A0, 0x1420A4, 0x157DC, 0x2AF9C),
    (0x142140, 0x142144, 0x157DC, 0x2AF9C),   # 141df0
    (0x142218, 0x14221C, 0x157DC, 0x2AF9C),   # 1421b4
    (0x142284, 0x142294, 0x203BC, 0x3FBF4), (0x142490, 0x14249C, 0x203BC, 0x3FBF4),   # 142268
    (0x142600, 0x14260C, 0x203BC, 0x3FBF4), (0x142608, 0x142610, 0x157DC, 0x2AF9C),
    (0x1426C8, 0x1426D0, 0x203BC, 0x3FBF4), (0x1428E0, 0x1428F0, 0x203BC, 0x3FBF4),   # 1424ec
    (0x14295C, 0x14296C, 0x157DC, 0x2AF9C),   # 142938
    (0x142A84, 0x142A8C, 0x157DC, 0x2AF9C),   # 142a38
    (0x142B90, 0x142BA4, 0x157E0, 0x2AFA0),   # 142b5c
    (0x142CC0, 0x142CD4, 0x157E2, 0x2AFA2),   # 142c88
    (0x142EAC, 0x142EC0, 0x157DC, 0x2AF9C),   # 142de4
    (0x1431C8, 0x1431CC, 0x157DC, 0x2AF9C),   # 143160
    (0x143298, 0x14329C, 0x157DC, 0x2AF9C),   # 1431f8
    (0x143358, 0x14335C, 0x157DC, 0x2AF9C),   # 1432b8
    (0x143438, 0x14343C, 0x157DC, 0x2AF9C), (0x1434A8, 0x1434AC, 0x157DC, 0x2AF9C),   # 143390
    (0x1436A0, 0x1436A4, 0x157DC, 0x2AF9C),   # 14360c
    (0x14387C, 0x143880, 0x157DC, 0x2AF9C),   # 1437e0
    (0x143938, 0x14393C, 0x157DC, 0x2AF9C),   # 143894
    (0x143984, 0x143988, 0x157DC, 0x2AF9C),   # 14394c
    (0x143E94, 0x143E98, 0x157DC, 0x2AF9C), (0x143F50, 0x143F58, 0x157E0, 0x2AFA0),   # 143e78
    (0x144164, 0x144168, 0x157DC, 0x2AF9C),   # 1440c8
    (0x144230, 0x144234, 0x157DC, 0x2AF9C),   # 144190
    (0x1443D8, 0x1443DC, 0x157DC, 0x2AF9C), (0x144484, 0x144488, 0x157DC, 0x2AF9C),   # 14426c
    (0x14474C, 0x144750, 0x157DC, 0x2AF9C),   # 1446b8
    (0x1448EC, 0x1448F4, 0x157E0, 0x2AFA0),   # 144880
    (0x144AA8, 0x144AB0, 0x157E0, 0x2AFA0),   # 144a48
    (0x145EF8, 0x145F00, 0x157E0, 0x2AFA0),   # 145e6c
    (0x1486F8, 0x1486FC, 0x157DC, 0x2AF9C),   # 14864c
    (0x1488BC, 0x1488C4, 0x3A1CC, 0x6BB28),   # 1488bc
    (0x148900, 0x148904, 0x3A1CC, 0x6BB28),   # 1488e8
    (0x14892C, 0x148930, 0x3A1D4, 0x6BB30), (0x1489D0, 0x1489D4, 0x3A1CC, 0x6BB28),
    (0x148A40, 0x148A44, 0x3A1D0, 0x6BB2C), (0x148A90, 0x148A94, 0x3A1D0, 0x6BB2C),
    (0x148A9C, 0x148AA8, 0x3A1CE, 0x6BB2A), (0x148AD4, 0x148ADC, 0x3A1D0, 0x6BB2C),
    (0x148AE8, 0x148AEC, 0x3A1CE, 0x6BB2A), (0x148B1C, 0x148B28, 0x3A1CC, 0x6BB28),   # 148910
    (0x148D4C, 0x148D50, 0x157DC, 0x2AF9C), (0x148DE8, 0x148DEC, 0x157DC, 0x2AF9C),   # 148c8c
    (0x148EE0, 0x148EE4, 0x157DC, 0x2AF9C),   # 148e24
    (0x148FF0, 0x148FF4, 0x157DC, 0x2AF9C), (0x149060, 0x149064, 0x157DC, 0x2AF9C),
    (0x1490E4, 0x1490E8, 0x157DC, 0x2AF9C),   # 148f00
    (0x14927C, 0x149280, 0x157DC, 0x2AF9C), (0x149304, 0x149308, 0x157DC, 0x2AF9C),   # 1491e4
    (0x149380, 0x149390, 0x203BC, 0x3FBF4), (0x1493C4, 0x1493D8, 0x157DC, 0x2AF9C),
    (0x1494E0, 0x1494E8, 0x157DC, 0x2AF9C), (0x149508, 0x149514, 0x203BC, 0x3FBF4),   # 14935c
    (0x149668, 0x149678, 0x203BC, 0x3FBF4), (0x1496CC, 0x1496D0, 0x157DC, 0x2AF9C),
    (0x1498BC, 0x1498C0, 0x203BC, 0x3FBF4), (0x14991C, 0x149920, 0x157DC, 0x2AF9C),
    (0x14995C, 0x149960, 0x203BC, 0x3FBF4), (0x1499E0, 0x1499EC, 0x203BC, 0x3FBF4),   # 149658
    (0x149F18, 0x149F1C, 0x399FC, 0x6AB80), (0x149F90, 0x149F94, 0x399FC, 0x6AB80),
    (0x149FF0, 0x149FF8, 0x399FC, 0x6AB80), (0x14A118, 0x14A124, 0x399FC, 0x6AB80),
    (0x14A1FC, 0x14A200, 0x399FC, 0x6AB80), (0x14A280, 0x14A284, 0x399FC, 0x6AB80),
    (0x14A3CC, 0x14A3D0, 0x157DC, 0x2AF9C), (0x14A41C, 0x14A420, 0x399FC, 0x6AB80),
    (0x14A424, 0x14A428, 0x157E0, 0x2AFA0), (0x14A4BC, 0x14A4C4, 0x157E0, 0x2AFA0),
    (0x14A514, 0x14A51C, 0x399FC, 0x6AB80), (0x14A58C, 0x14A590, 0x399FC, 0x6AB80),
    (0x14A604, 0x14A608, 0x399FC, 0x6AB80), (0x14A670, 0x14A674, 0x399FC, 0x6AB80),
    (0x14A70C, 0x14A714, 0x399FC, 0x6AB80), (0x14A794, 0x14A79C, 0x399FC, 0x6AB80),
    (0x14A840, 0x14A84C, 0x399FC, 0x6AB80), (0x14A90C, 0x14A918, 0x399FC, 0x6AB80),
    (0x14A93C, 0x14A948, 0x399FC, 0x6AB80), (0x14A94C, 0x14A950, 0x157DC, 0x2AF9C),
    (0x14AA48, 0x14AA4C, 0x399FC, 0x6AB80), (0x14AA50, 0x14AA54, 0x157E0, 0x2AFA0),
    (0x14AAD8, 0x14AADC, 0x399FC, 0x6AB80), (0x14AAE0, 0x14AAE4, 0x157E0, 0x2AFA0),
    (0x14AB68, 0x14AB6C, 0x399FC, 0x6AB80), (0x14AB70, 0x14AB74, 0x157E0, 0x2AFA0),
    (0x14ABF8, 0x14ABFC, 0x399FC, 0x6AB80), (0x14AC00, 0x14AC04, 0x157E0, 0x2AFA0),
    (0x14AC78, 0x14AC7C, 0x399FC, 0x6AB80), (0x14ACF4, 0x14ACF8, 0x399FC, 0x6AB80),
    (0x14AD58, 0x14AD5C, 0x399FC, 0x6AB80), (0x14ADCC, 0x14ADD0, 0x399FC, 0x6AB80),
    (0x14AE30, 0x14AE34, 0x399FC, 0x6AB80), (0x14AEA4, 0x14AEA8, 0x399FC, 0x6AB80),
    (0x14AF24, 0x14AF38, 0x399FC, 0x6AB80),   # 149e6c
    (0x14B128, 0x14B130, 0x157EC, 0x2AFAC),   # 14b0b0
    (0x14B234, 0x14B23C, 0x157E0, 0x2AFA0),   # 14b1c4
    (0x14B790, 0x14B7A0, 0x3FBF4, 0x73828),   # 14b6ac
    (0x3D9270, 0x3D9278, 0x3FBF4, 0x73828),   # 3d8ad4
    (0x5B6CBC, 0x5B6CC8, 0x203C0, 0x3FBF8), (0x5B6D74, 0x5B6D7C, 0x399FC, 0x6AB80),   # 5b6c78
    (0x5B7128, 0x5B712C, 0x203BC, 0x3FBF4), (0x5B7134, 0x5B713C, 0x399FC, 0x6AB80),   # 5b7088
    (0x5B7788, 0x5B7790, 0x399FC, 0x6AB80),   # 5b7744
    (0x5B9234, 0x5B9240, 0x399FC, 0x6AB80),   # 5b91e0
    (0x661778, 0x66177C, 0x399FC, 0x6AB80), (0x661970, 0x661974, 0x399FC, 0x6AB80),   # 660c80
    (0x6623E0, 0x6623E4, 0x399FC, 0x6AB80),   # 6620bc
    (0x663C98, 0x663CA4, 0x203C0, 0x3FBF8),   # 663bac
    (0x6E0E10, 0x6E0E28, 0x203C6, 0x3FBFE), (0x6E0E60, 0x6E0E64, 0x203BC, 0x3FBF4),
    (0x6E0FDC, 0x6E0FE4, 0x203BC, 0x3FBF4),   # 6e0c44
    (0x708A94, 0x708A98, 0x399FC, 0x6AB80),   # 708258
    (0x72475C, 0x724760, 0x399FC, 0x6AB80),   # 723ea0
]
EQUIP_BOX_BOUNDS = [(s, 2000, 4000) for s in (   # mov / cmp #2000 over the hunter box (notes/equip-box.md bounds)
    0x1413C0, 0x141458, 0x1417F8, 0x14186C, 0x141D38, 0x141DAC, 0x141EF8, 0x142288, 0x142460, 0x1424D4, 0x142528,
    0x1428E4, 0x145798, 0x148888, 0x148B0C, 0x14966C, 0x149938, 0x1499D0, 0x149A20, 0x149AC0, 0x3E8768, 0x3E9054,
    0x3E905C, 0x3E9088)] + [(s, 16000, 32000) for s in (0x141418, 0x141850, 0x141D90, 0x14893C)] + [
    (0x1488F4, 124, 249)]   # E's getter 0x1488e8: index >> 4 <= 124 (index < 2000)
# The size: 0x525878(sUserInfo) = p (box upgrades), the hunter box 1000 + 200 x (p + f). Each live call of it for
# the hunter box (kind 0) or for either box (shared: the multiplier register, 200 or 100) becomes a jump to its own
# trampoline (equip_size_asm): GU's function, then equipbox.c equip_size_c(p, sUserInfo, multiplier), which returns
# 5 + 2p + f for a 4000-entry hunter box (2000 + 400 x (p + f)), else p; back at the call + 4. Calls whose result is
# dropped (18) and the Palico box's own (39) stay GU's (tools/study/equip_box_scan.py formula).
EQUIP_SIZE_FN = 0x525878
EQUIP_SIZE_CALLS = [(s, None) for s in (   # kind 0: multiplier 200
    0x140F88, 0x141688, 0x1416E4, 0x141E4C, 0x1427E4, 0x1429F8, 0x142B28, 0x142C44, 0x142D9C, 0x143110, 0x1439D0,
    0x144BAC, 0x144C3C, 0x1456FC, 0x145844, 0x1458B8, 0x1459E4, 0x145A54, 0x145ADC, 0x145B20, 0x145C38, 0x145D80,
    0x145DD0, 0x146D60, 0x14914C, 0x149810, 0x149878, 0x1499A4, 0x149B88, 0x149CF0, 0x149D78, 0x149E00, 0x14A1C4,
    0x14A750, 0x14A804, 0x14A8F0, 0x14ACB8, 0x14AD20, 0x14AD90, 0x14ADF8, 0x14AE68, 0x14AEEC, 0x14AF78, 0x14AFC0)] + [
    (0x141930, 4), (0x1419AC, 9), (0x141A5C, 6), (0x143260, 10), (0x143320, 10), (0x1433F0, 6), (0x14345C, 8),
    (0x143664, 7), (0x143838, 7), (0x1438FC, 9), (0x14412C, 7), (0x1441F8, 9), (0x1442C0, 6), (0x144394, 7),
    (0x144444, 7), (0x14450C, 7), (0x144714, 5), (0x1486C0, 6), (0x148D04, 11), (0x148DA4, 10), (0x148EA0, 8),
    (0x148F5C, 4), (0x149024, 5), (0x149244, 4), (0x14A068, 4), (0x14A314, 5), (0x14A384, 5)]   # shared: rN
EQUIP_SIZE_HOOKS = [('eqsize_%x' % s, s) for s, _ in EQUIP_SIZE_CALLS]   # their hook window entries


def is_arm_imm(x):
    return any(((x << 2 * r) | (x >> (32 - 2 * r))) & 0xFFFFFFFF < 256 if r else x < 256 for r in range(16))


def split_imm(v):
    """v as a + b, b an ARM modified immediate and a one (two adds, as GU has them) or else its negation (a sub)"""
    for sub in (0, 1):
        for k in range(0, 32, 2):
            for b in (v & ~((1 << k) - 1), ((v >> k) + 1 << k) & 0xFFFFFFFF):
                a = (v - b) & 0xFFFFFFFF
                if is_arm_imm(b) and not sub and is_arm_imm(a): return a, b
                if is_arm_imm(b) and sub and is_arm_imm(-a & 0xFFFFFFFF): return a - (1 << 32), b
    raise ValueError('%#x: no add / sub pair' % v)


def equip_box_patches(img):
    """(site, old, new) words of the 4000-entry box: EQUIP_BOX_PAIRS and EQUIP_BOX_BOUNDS, each asserted against
    GU's word (the size calls are hook window entries: checked here)"""
    word = lambda a: struct.unpack_from('<I', img, a)[0]
    imm16 = lambda w: (w >> 4) & 0xF000 | w & 0xFFF
    with16 = lambda w, v: (w & 0xFFF0F000) | (v & 0xF000) << 4 | (v & 0xFFF)

    def addsub(w):                                   # add / sub rD, rN, #imm (AL) -> its signed immediate
        assert (w & 0xFFE00000) in (0xE2800000, 0xE2400000), hex(w)
        r, x = (w >> 8) & 15, w & 0xFF
        x = ((x >> 2 * r) | (x << (32 - 2 * r))) & 0xFFFFFFFF if r else x
        return x if (w >> 21) & 15 == 4 else -x

    out = []
    for a, b, gu, ours in EQUIP_BOX_PAIRS:
        wa, wb = word(a), word(b)
        if (wa & 0x0FF00000) == 0x03000000:          # movw / movt of one register
            assert (wb & 0x0FF00000) == 0x03400000 and (wa ^ wb) & 0xF000 == 0, 'equip box pair %x %x' % (a, b)
            assert imm16(wa) | imm16(wb) << 16 == gu, 'equip box pair %x: %#x' % (a, imm16(wa) | imm16(wb) << 16)
            out += [(a, wa, with16(wa, ours & 0xFFFF)), (b, wb, with16(wb, ours >> 16))]
            continue
        assert (addsub(wa) + addsub(wb)) & 0xFFFFFFFF == gu and (wb >> 16) & 15 == (wa >> 12) & 15, \
            'equip box pair %x %x' % (a, b)                 # add + add: the first's result into the second
        for site, w, v in zip((a, b), (wa, wb), split_imm(ours)):
            out.append((site, w, arm_imm((w & ~0x01E00000) | (4 if v >= 0 else 2) << 21, abs(v))))
    for site, gu, ours in EQUIP_BOX_BOUNDS:
        w = word(site)
        assert (w & 0xFDE00000) in (0xE1A00000, 0xE1400000) and w & 0x02000000 and arm_imm(w, gu) == w, \
            'equip box bound %x: %08x' % (site, w)    # mov / cmp #imm
        out.append((site, w, arm_imm(w, ours)))
    for site, _ in EQUIP_SIZE_CALLS:
        w = word(site)
        off = w & 0xFFFFFF
        assert (w & 0xFF000000) == 0xEB000000 and site + 8 + 4 * (off - (off & 0x800000) * 2) == EQUIP_SIZE_FN, \
            'equip box size call %x: %08x' % (site, w)
    return out


def equip_size_asm():
    """the size calls' trampolines (EQUIP_SIZE_CALLS), each entered from its call's site through the hook window
    with lr free (the call would have set it), r0 = sUserInfo; GU's function, equip_size_c, back at the call + 4"""
    if FORGE:
        # Forge's hook takes two words, a size call is one: the plugin hooks GU's function at its entry instead
        # (forge_tables_asm), and forge_plugin.c equip_size_forge_c tells the calls above by their return address.
        # Entered as the function (r0 = sUserInfo); equip_size_gu is Forge's original, written by forge_plugin.c.
        return '\n'.join([
            '    .pushsection .data.hookret, "aw"', '    .align 2', '    .global equip_size_gu',
            '    .hidden equip_size_gu', 'equip_size_gu: .word 0', '    .popsection',
            '    .global equip_size_forge', '    .hidden equip_size_forge', '    .align 2', 'equip_size_forge:',
            '    push    {r4-r11, lr}', '    push    {r0}', '    ldr     ip, .Leqsize_gu', '.Leqsize_pc:',
            '    add     ip, pc, ip', '    ldr     ip, [ip]', '    blx     ip', '    ldr     r1, [sp]',
            '    ldr     r2, [sp, #36]', '    add     r3, sp, #4', '    bl      equip_size_forge_c',
            '    add     sp, sp, #4', '    pop     {r4-r11, pc}',
            '.Leqsize_gu: .word equip_size_gu - (.Leqsize_pc + 8)']) + '\n'
    out = ['    .pushsection .data.hookret, "aw"', '    .align 2',
           'equip_size_gu: .word %s' % main_ref(EQUIP_SIZE_FN), '    .popsection']
    for site, reg in EQUIP_SIZE_CALLS:
        name = 'eqsize_%x' % site
        out += ['    .global %s_tramp' % name, '    .hidden %s_tramp' % name, '    .align 2', '%s_tramp:' % name,
                '    push    {r0, r1}', '    ldr     ip, .L%s_gu' % name, '.L%s_pc:' % name, '    add     ip, pc, ip',
                '    ldr     ip, [ip]', '    blx     ip', '    pop     {r1, r2}',
                '    mov     r2, %s' % ('#200' if reg is None else 'r%d' % reg), '    bl      equip_size_c']
        t, d = jump_main(name, 'ret', site + 4)
        out += t + ['.L%s_gu: .word equip_size_gu - (.L%s_pc + 8)' % (name, name)]
        out += ['    .pushsection .data.hookret, "aw"', '    .align 2'] + d + ['    .popsection']
    return '\n'.join(out) + '\n'


def item_patches(img):
    """(site, old, new) words for ITEMS_APPENDED items past 2991 (none without)"""
    if not ITEMS_APPENDED: return []
    n, out = ITEMS_APPENDED, []
    word = lambda a: struct.unpack_from('<I', img, a)[0]
    imm16 = lambda w: (w >> 4) & 0xF000 | w & 0xFFF
    for site in ITEM_BOUND_SITES:
        w = word(site)
        assert imm16(w) in (0xBAD, 0xBAE, 0xBAF), 'item bound %x: %x' % (site, w)
        out.append((site, w, movw_imm(w, imm16(w) + n)))
    return out


GOT_FILES = 0x1839618                          # data word -> reg_files, written by module_init
CLONE_RATHIAN = 'CLONE_RATHIAN' in os.environ.get('GOG_DEFINES', '')   # test: Rathian's class / files for every monster
# (NATIVE_DONOR, test: keep the donor's manifest = game file IDs, is handled by port.c)


def reg_tables_asm(img):
    """tables.S: copies of the registry tables + one entry per ported monster (registry order)."""
    out = ['    .section .data.reg, "aw"']
    for sym, addr, n, size, ptr in REG_TABLES:
        if sym == 'reg_pairs':
            vals = ['0x%x' % w for w in struct.unpack_from('<%dI' % (2 * n), img, addr)]
            for m in MONSTERS:
                vals += ['0x%x' % m['em_id'], str(m['registry_index'])]
            vals += ['0xffffffff', '0xffffffff']        # sentinel (the search reads one pair past the last)
        else:
            raw = [int.from_bytes(img[addr + i * size:addr + (i + 1) * size], 'little') for i in range(n)]
            if ptr:
                assert all(0 < v < MAIN_IMAGE_END for v in raw), sym   # DTIs live in bss
                vals = [main_ref(v) for v in raw]
            else:
                vals = ['0x%x' % v for v in raw]
            for k, m in enumerate(MONSTERS):
                donor = 0 if CLONE_RATHIAN else m['donor_index']
                if sym == 'reg_dti' and 'gu_class' in package(m) and not CLONE_RATHIAN:
                    vals.append(main_ref(gu_class_dti(m, raw)))
                elif sym == 'reg_dti':
                    vals.append(vals[0] if CLONE_RATHIAN else 'g_%s_dti' % package(m)['code'])
                elif sym == 'reg_files':
                    vals.append('port_manifests + %d' % (51 * 4 * k))   # donor's, then the data file's (port.c)
                elif sym == 'reg_u16':
                    vals.append(vals[donor + 1])       # index 137 + k lives at [138 + k]
                elif sym == 'reg_mapicon':
                    em = m['em_id'] & 0xff
                    if em >= len(vals):                # a new em number: its own size class (a GU one keeps GU's)
                        vals += ['0'] * (em + 1 - len(vals))
                        vals[em] = str(m['mapicon_class'])
                elif sym == 'reg_icon' and not CLONE_RATHIAN and 'ui_icon' in m:
                    vals.append(str(m['ui_icon']))     # own icon cell (tools/ui_icons.py), else the donor's
                else:
                    vals.append(vals[donor])
                if sym == 'reg_icon' and 'companion_of' not in m and 'save_index' in m:   # (a lessee: save.c)
                    # the save slot (an unused 'dummy' index, main.c stats_add) shows the monster's icon: the quest
                    # result's size records name the slot's ID (icon accessor 0x560ca4(mgr, id) = table[index of id]),
                    # GU's dummies have the filler cell 109 (user 2026-10-26: "the icons are all rocks")
                    vals[m['save_index']] = vals[-1]
        directive = '.hword' if size == 2 else '.word'
        out += ['    .global %s' % sym, '    .hidden %s' % sym, '    .align 2', '%s:' % sym]
        for i in range(0, len(vals), 8):
            out.append('    %s %s' % (directive, ', '.join(vals[i:i + 8])))
    return '\n'.join(out) + '\n'


def monsters_c(stub=False):
    """port_monsters.c: the registered monsters for the core (port.h)"""
    out = ['/* port_monsters.c: generated by module/build.py from allocations.toml + package.toml -- do not edit */',
           '#include "port.h"']
    own = [m for m in MONSTERS if 'gu_class' not in package(m)]      # gu_class monsters register no class
    codes = []                                                       # entries sharing a class register it once
    for m in own:
        if package(m)['code'] not in codes: codes.append(package(m)['code'])
    out += ['void %s_register_class(void);' % c for c in codes]
    own = [next(m for m in own if package(m)['code'] == c) for c in codes]
    port = {m['name']: k for k, m in enumerate(MONSTERS)}
    stages = alloc.stages()                  # port_stages: one per map with [stage] (port.h)
    data_maps = [e['name'] for e in alloc.map_data()]   # maps with a data file of their own: slots PORT_N + k
    board = {}                               # the stage's board name: a monster's [monster.append] stage_name
    for m in MONSTERS:
        if m.get('append', {}).get('stage_name'):
            mp = alloc.stage_map(m)
            assert mp and mp not in board, (m['name'], mp, 'one stage_name per map')
            board[mp] = GU_QUEST_MESSAGE + alloc.offset(m['name'], 'stage_name')
    for e in alloc.map_data():               # or the map's own ([map.append] stage_name: no monster of its own)
        if e['append'].get('stage_name'):
            assert e['name'] not in board, (e['name'], 'one stage_name per map')
            board[e['name']] = GU_QUEST_MESSAGE + alloc.offset(e['name'], 'stage_name')
    routes = {mp: [] if stub else map_routes(mp) for mp in stages}   # stub: no GU main to read the manifests from
    for k, mp in enumerate(stages):          # the map's routes (port.h port_route, port.c route_c)
        out.append('static const struct port_route routes_%d[] = {%s};' % (k, ' '.join(
            '{0x%x, 0x%x, 0x%x, %d, %d}, /* %s */' % r for r in routes[mp]) or '{0, 0, 0, -1, 0}'))
    out.append('const struct port_stage port_stages[] = {')
    for k, mp in enumerate(stages):
        t = paths.package_toml(mp)
        st = stage_alias_of(mp)
        mr = st.get('maprec', []) + [[0, 0, 0]] * (PORT_STAGE_AREAS - len(st.get('maprec', [])))
        links = [0] * PORT_STAGE_AREAS       # port.h links: both directions of each exit
        for a, b in st.get('links', []):
            links[a] |= 1 << b; links[b] |= 1 << a
        bgm = next((e.get('bgm_ids', [0])[0] for e in alloc.maps() if e['name'] == mp), 0)   # its own battle theme
        bgm_hash = zlib.crc32(alloc.battle_stqr_path(t['folder']).encode('ascii')) ^ 0xFFFFFFFF if bgm else 0
        climb = climb_rule(st)               # port.h climb_rule / climb_species / no_climb_walls (stage_alias.c)
        out.append('    {"%s", %d, %d, 0x%x, 0x%x, %d, {%s}, {%s}, {%s}, %sf, %d, 0x%x, %d, {%s}, %d, routes_%d, %d, '
                   '0x%x, 0x%x, %d, %d, {0x%x, 0x%x, 0x%x, 0x%x}, 0x%x, 0x%x},'
                   % (mp, t['gu_stage'], t['folder'], sum(1 << a for a in st.get('hold_kobj_areas', [])),
                      sum(1 << (kk - 48) for kk in st.get('kinds', [])), len(st.get('maprec', [])),
                      ', '.join('%rf' % float(r[0]) for r in mr), ', '.join('%d' % r[1] for r in mr),
                      ', '.join('%d' % r[2] for r in mr), repr(float(st.get('wholemap_k', 0))), board.get(mp, 0),
                      sum(1 << a for a in st.get('ceiling_areas', [])), int(bool(st.get('links'))),
                      ', '.join('0x%x' % v for v in links),
                      len(routes[mp]), k, data_maps.index(mp) if mp in data_maps else -1, bgm, bgm_hash,
                      int(bool(st.get('wall_bit26_4u'))), *climb, sum(1 << a for a in st.get('walk_areas', []))))
    out.append('    {0}' if not stages else '')
    out.append('};')
    out.append('const struct port_tour port_tours[] = {')
    pq = alloc.pkg_quests()
    for t in pq:                             # quest-list order (tools/alloc.py pkg_quests): tours, shared packages'
        assert t['map'] or not t['tour'], (t['quest'], 'a tour without its map')
        out.append('    {%d, %d, %d, %d},   /* %s%s */' % (t['quest'], stages.index(t['map']) + 1 if t['map'] else 0,
                                                       port[t['after']], int(t['tour']), t['pkg'],
                                                       ' on %s' % t['map'] if t['map'] and not t['tour'] else ''))
    out.append('    {0}' if not pq else '')
    out.append('};')
    import board_order                       # tools/board_order.py: each ported quest's anchor on its board (C10)
    rows = [] if stub else board_order.plan()[1]   # stub: no board rows, for a compile without GU's files (it reads
                                                   # GU's quest boards: tools/ci_compile.py)
    out.append('const struct port_board port_boards[] = {')
    pqi = [t['quest'] for t in alloc.pkg_quests()]
    for m, q, a, why in rows:                # a shared package's quest: monster 255, k = its port_tours index
        mk = (port[m['name']], m['quests'].index(q['qid'])) if m['name'] in port else (255, pqi.index(q['qid']))
        out.append('    {%d, %d, %d, %d},   /* %s: %s */' % (q['qid'], a, mk[0], mk[1], m['name'], why.replace('*/', '')))
    out.append('    {0}' if not rows else '')
    out.append('};')
    out.append('const int port_board_n = %d;' % len(rows))
    qm = [(q, stages.index(mp) + 1, m['name']) for m in MONSTERS for q, mp in m.get('quest_maps', [])]
    out.append('const struct port_quest_map port_quest_maps[] = {%s};' % (' '.join(
        '{%d, %d}, /* %s */' % r for r in qm) or '{0, 0}'))
    out.append('const int port_quest_map_n = %d;' % len(qm))
    # the entries' 4U stage cases on their maps' aliases (allocations.toml ai_stage_maps, the map's [stage] ai_stage;
    # port.h port_ai_case, module/stage_alias.c port_ai_stage)
    ac = [(port[m['name']], stages.index(mp) + 1, paths.package_toml(mp)['stage']['ai_stage'], m['name'], mp)
          for m in MONSTERS for mp in m.get('ai_stage_maps', [])]
    assert all(27 < v < 256 for _, _, v, _, _ in ac), ac
    out.append('const struct port_ai_case port_ai_cases[] = {%s};' % (' '.join(
        '{%d, %d, %d}, /* %s on %s */' % r for r in ac) or '{0, 0, 0}'))
    out.append('const int port_ai_case_n = %d;' % len(ac))
    data = alloc.data_entries()              # data slots: monsters (index = port index), maps (PORT_N + port_stages[].data),
    names = [m['name'] for m in MONSTERS] + data_maps   # then the shared packages'
    names += [e['name'] for e in data if e['name'] not in names]
    out.append('const char *const port_data_names[] = {%s};' % ', '.join('"%s"' % n for n in names))
    out.append('const uint8_t port_data_order[] = {%s};' % ', '.join('%d' % names.index(e['name']) for e in data))
    out.append('const struct port_monster port_monsters[] = {')
    owner_pkg = {qid: alloc.package(o) for o in MONSTERS for qid in o.get('quests', [])}   # quest -> owner's package
    for m in MONSTERS:
        q, s = [(m.get(k, []) + [0] * QUESTS_PER_ENTRY)[:QUESTS_PER_ENTRY] for k in ('quests', 'quest_slots')]
        st = stage_alias(m)
        stage = stages.index(alloc.stage_map(m)) + 1 if st else 0
        sz = package(m).get('size', {}).get(m['name'], [])
        assert len(sz) in (0, 1, 4) and all(v > 0 for v in sz), (m['name'], sz)   # [base] or [base, mini, silver, gold]
        sz = sz + [0] * (4 - len(sz))
        alt = m.get('standin_alt', [0])         # [stand-in ID, quest IDs...] (port.h standin_alt)
        assert not alt[0] or (len(alt) > 1 and set(alt[1:]) <= set(m.get('quests', []))), (m['name'], alt)
        alt_mask = sum(1 << m['quests'].index(qid) for qid in alt[1:])
        sn = m.get('append', {}).get('stage_name', 0)   # the alias's board name (its stage's board_name)
        assert sn in (0, 1) and (not sn or 'stage_alias' in m), (m['name'], sn)
        si = m.get('save_index', 0)             # 0: save = "lease" (module/save.c)
        gq = (m.get('guest_in', []) + [0] * QUESTS_PER_ENTRY)[:QUESTS_PER_ENTRY]   # port.h guest_in
        sq = m.get('stage_alias_quests', m.get('quests', []))   # port.h stage_mask: its quests on the alias
        assert set(sq) <= set(m.get('quests', [])) and (st or 'stage_alias_quests' not in m), (m['name'], sq)
        stage_mask = sum(1 << k for k, qid in enumerate(m.get('quests', [])) if qid in sq) if st else 0
        guest_other = sum(1 << k for k, qid in enumerate(m.get('guest_in', []))   # port.h guest_other
                          if owner_pkg[qid] != alloc.package(m))
        ns = m.get('guest_no_standin', [])      # port.h guest_no_standin (tools/alloc.py checks the list)
        guest_no_standin = sum(1 << k for k, qid in enumerate(m.get('guest_in', [])) if qid in ns)
        assert len(ns) == bin(guest_no_standin).count('1') and not guest_no_standin & ~guest_other, (m['name'], ns)
        assert not guest_other or m['em_id'] < 0x1000, (m['name'], 'notes.c GUEST_KEY: 0xe000 | em ID')
        out.append('    {"%s", 0x%x, %d, %d, 0x%x, %d, 0x%x, %d, %d, {%s}, {%s}, %s, %d, '
                   '%d, {%s}, %d, 0x%x, 0x%x, %d, {%s}, 0x%x, 0x%x, 0x%x},' % (
            m['name'], m['em_id'], m['registry_index'], m['donor_index'], m.get('standin_id', 0), si,
            0x1064 + si - 105 if si else 0, m['name_entry'], m.get('notes_entry', 0),
            ', '.join('%d' % v for v in q), ', '.join('%d' % v for v in s),
            '%s_register_class' % package(m)['code'] if m in own else '0', port.get(m.get('companion_of'), -1),
            stage, ', '.join('%rf' % float(v) for v in sz), int(m.get('quest_append', False)), alt[0], alt_mask,
            int(m.get('save') == 'lease'), ', '.join('%d' % v for v in gq), stage_mask, guest_other,
            guest_no_standin))
    return '\n'.join(out + ['};']) + '\n'


GU_QUEST_MESSAGE = 120   # GU's questMessage strings (resident_eng.arc GUI\06_msg): stage names 4..28, 114..119
PORT_STAGE_AREAS = 13    # port.h: area map records and area links per alias
FILES_TABLE, FILEID_TABLE = 0x1732A68, 0x15A0CE0   # registry index -> manifest (51 file IDs); file ID -> (hash, type)


def stage_alias_of(mp):
    """[stage] of map package mp, checked (module/stage_alias.c port_stages): besides the alias, a map may give the GU
    monsters' area moves on it (ceiling_areas, links = [[area, area]...] direct exits: port.h),
    4U's bit-26 wall rule for its 4U collision (wall_bit26_4u: stage_alias.c stage_bit26_c), its climb rule
    (climb_species, no_climb_walls: climb_rule below, stage_alias.c "climb rule") and its areas with a rock ceiling,
    which no area move flies out of or into (walk_areas: stage_alias.c stage_walk_c)"""
    st = paths.package_toml(mp).get('stage')
    if not st or not st.get('kinds'):
        sys.exit('maps/%s/package.toml: [stage] needs kinds' % mp)
    assert all(48 <= k < 80 for k in st['kinds']) and all(0 <= a < 8 for a in st.get('hold_kobj_areas', [])), st
    assert (49 in st['kinds']) == bool(st.get('maprec')) and len(st.get('maprec', [])) <= PORT_STAGE_AREAS, st
    assert (55 in st['kinds']) == bool(st.get('wholemap_k')), st
    assert isinstance(paths.package_toml(mp).get('gu_stage'), int), (mp, 'no gu_stage')
    assert all(0 <= a < 16 for a in st.get('ceiling_areas', [])), st
    assert all(isinstance(a, int) and 0 < a < 16 for a in st.get('walk_areas', [])), st
    assert all(0 <= a < PORT_STAGE_AREAS and 0 <= b < PORT_STAGE_AREAS for a, b in st.get('links', [])), st
    climb_rule(st)
    return st


CLIMB_WALLS = [27, 10]   # [stage] no_climb_walls default: the wall attribute bits of every climb search found in GU's
                         # classes (bit 10 ledges / climbing walls, bit 27 tall walls); bit 16
                         # (drop edges, the way down from a ledge) only when listed


def climb_rule(st):
    """[stage] climb_species = [GU em type, ...] (the map's climb rule, stage_alias.c: only these species climb walls
    or cling to ceilings while a quest on the alias runs; every variant of a type counts) and no_climb_walls = [wall
    attribute bit, ...] -> (climb_rule, 4 words of species bits, wall bit mask) for port.h's port_stage"""
    if 'climb_species' not in st:
        assert 'no_climb_walls' not in st, ('[stage] no_climb_walls needs climb_species', st)
        return (0, 0, 0, 0, 0, 0)
    sp, walls = st['climb_species'], st.get('no_climb_walls', CLIMB_WALLS)
    assert sp and all(isinstance(t, int) and 0 < t < 128 for t in sp), ('climb_species: GU em types 1..127', sp)
    assert walls and all(isinstance(b, int) and 0 <= b < 32 for b in walls), ('no_climb_walls: bits 0..31', walls)
    words = [sum(1 << (t & 31) for t in sp if t >> 5 == w) for w in range(4)]
    return (1, *words, sum(1 << b for b in set(walls)))


def map_routes(mp):
    """[(GU file ID, path hash, type, port, field, what)] of map mp's routes (package.toml [routes] = {GU monster arc
    name: [area file kinds]}, alloc.ROUTE_FIELDS): each a GU monster's area file of its registry manifest -> the map's
    own copy at alloc.route_path, in its map_com arc (module/port.c route_c), port -1. Then [port_routes] = {ported arc
    name: {routes = a [routes] arc, monster_4u}}: the port's own file of each of that arc's kinds (its manifest field,
    known only from its data file: port.c reads it at run time, file ID 0 here) -> the same copy; its donor must be that
    GU monster (its files hold the donor's records for the map, the ports' area-file rule)"""
    toml = paths.package_toml(mp)
    routes, ports = toml.get('routes', {}), toml.get('port_routes', {})
    assert routes or not ports, (mp, '[port_routes] name [routes] copies: the map has none')
    if not routes: return []
    img = open(MAIN_IMG, 'rb').read()
    pairs = dict(struct.unpack_from('<II', img, alloc.GU_PAIRS + 8 * i) for i in range(alloc.GU_COUNT))   # id -> index
    folder, out = toml['folder'], []
    em_id = lambda em: int(em[2:5]) | int(em[6:8]) << 8                 # 'em021_00' -> 0x15
    for em, kinds in sorted(routes.items()):        # 'em021_00' = [kind, ...]
        assert all(k in alloc.ROUTE_FIELDS for k in kinds), (mp, em, kinds)
        index = pairs[em_id(em)]
        man = struct.unpack_from('<51I', img, struct.unpack_from('<I', img, FILES_TABLE + 4 * index)[0])
        for kind in kinds:
            fid = man[alloc.ROUTE_FIELDS[kind]]
            gtype = struct.unpack_from('<II', img, FILEID_TABLE + 8 * fid)[1]
            h = zlib.crc32(alloc.route_path(em, kind, folder).encode('ascii')) ^ 0xFFFFFFFF
            out.append((fid, h, gtype, -1, 0, '%s %s' % (em, kind)))
    port = {m['em_id']: k for k, m in enumerate(MONSTERS)}
    for em, spec in sorted(ports.items()):          # after the GU routes: a manifest field still the donor's (data
        gu = spec['routes']                         # file not read) matches the donor's own route first
        assert em_id(em) in port and gu in routes and set(spec) == {'routes', 'monster_4u'}, (mp, em, spec)
        m = MONSTERS[port[em_id(em)]]
        assert m['donor_index'] == pairs[em_id(gu)], (mp, em, 'its donor is not', gu)
        for kind in routes[gu]:
            h, gtype = next((hh, t) for _, hh, t, p, _, w in out if p < 0 and w == '%s %s' % (gu, kind))
            out.append((0, h, gtype, port[em_id(em)], alloc.ROUTE_FIELDS[kind], '%s %s -> %s' % (em, kind, gu)))
    return out


def stage_alias(m):
    """[stage] of the map an entry with allocations.toml stage_alias requires (maps/<map>/package.toml, alloc.stage_map;
    module/stage_alias.c): kinds = arc path kinds
    redirected to the folder (49 mapUI, 54 map_com, 55 language map_com, 56 stage, 58 area), hold_kobj_areas = areas
    whose KowareObjs keep GU's quest-start command 0 from playing, maprec = the area map records [k, x, y] per area
    (with kind 49), wholemap_k = the whole-map record scale (with kind 55)"""
    if 'stage_alias' not in m: return {}
    try:
        mp = alloc.stage_map(m)
    except KeyError as e:
        sys.exit(str(e))
    st = paths.package_toml(mp).get('stage')
    if not st or not st.get('kinds'):
        sys.exit('%s: stage_alias needs [stage] kinds in maps/%s/package.toml' % (m['name'], mp))
    assert all(48 <= k < 80 for k in st['kinds']) and all(0 <= a < 8 for a in st.get('hold_kobj_areas', [])), st
    assert (49 in st['kinds']) == bool(st.get('maprec')) and len(st.get('maprec', [])) <= PORT_STAGE_AREAS, st
    assert (55 in st['kinds']) == bool(st.get('wholemap_k')), st
    return st

OUT =os.path.join(HERE, 'out_forge' if FORGE else 'out')
EXTRA_DEFINES = ['-D' + d for d in os.environ.get('GOG_DEFINES', '').split()]
CFLAGS = ['--target=armv7a-none-eabihf', '-mcpu=cortex-a57', '-marm', '-mfloat-abi=hard',
          '-fPIC', '-fvisibility=hidden', '-ffreestanding', '-fno-builtin', '-nostdlib', '-O2', '-Wall', '-Wextra',
          '-fno-exceptions', '-fno-unwind-tables', '-fno-asynchronous-unwind-tables']
CFLAGS += ['-DFORGE_MAIN_MARK=0x%x' % FORGE_MAIN_MARK, '-DFORGE_MAIN_END=0x%x' % MAIN_IMAGE_END]   # forge_plugin.c


def run(*a):
    r = subprocess.run(a, capture_output=True, text=True)
    if r.returncode:
        sys.exit('FAILED: %s\n%s%s' % (' '.join(a), r.stdout, r.stderr))
    if r.stderr.strip():
        sys.stderr.write(r.stderr)   # warnings of a successful compile (were dropped before 2026-10-19)
    return r.stdout


# NEON "3 registers, different lengths" ops (widening / narrowing / long multiply): MHGU Recomp's interpreter stops
# on them ("unsupported neon 3diff", frenzy Test 1, 2026-11-29), and clang's auto-vectorizer emits them by itself
NEON_3DIFF = re.compile(r'\tv(?:r?addhn|r?subhn|add[lw]|sub[lw]|abal|abdl|mlal|mlsl|mull|qdml[as]l|qdmull)\.')


def neon_check(elf):
    """fail the build when the module holds an instruction MHGU Recomp cannot run, naming the function"""
    fn, bad = '?', []
    for line in run('llvm-objdump', '-d', '--no-show-raw-insn', elf).splitlines():
        m = re.match(r'[0-9a-f]+ <(.+)>:', line)
        if m: fn = m.group(1)
        elif NEON_3DIFF.search(line): bad.append('%s: %s' % (fn, line.strip()))
    if bad:
        sys.exit('NEON widening ops (MHGU Recomp cannot run them; `#pragma clang loop vectorize(disable)` on the loop '
                 'or rewrite it):\n  ' + '\n  '.join(bad))


def displaced_ok(w):
    """reject instructions that depend on their address or change control flow."""
    if (w >> 28) == 0xF: return False
    if (w & 0x0E000000) == 0x0A000000: return False              # b / bl
    if (w & 0x0FFFFFF0) == 0x012FFF10: return False              # bx
    if (w & 0x0F8003F0) == 0x06800070:                           # sxt*/uxt*: Rn = 15 means no accumulate
        return ((w >> 12) & 15) != 15 and (w & 15) != 15
    if (w & 0x0FB00000) == 0x03000000:                           # movw / movt: bits 16-19 are imm4, not Rn
        return ((w >> 12) & 15) != 15
    if ((w >> 16) & 15) == 15 and (w & 0x0C000000) in (0x04000000, 0x00000000): return False  # Rn = pc
    if ((w >> 12) & 15) == 15: return False                      # Rd = pc
    if (w & 0x0F000000) == 0x0D000000 and ((w >> 16) & 15) == 15: return False  # vldr [pc]
    return True


def is_ldr_pc_lit(w):
    """ldr rd, [pc, #+-imm] (AL)"""
    return (w & 0xFF7F0000) == 0xE51F0000 and ((w >> 12) & 15) != 15


def branch_into(img, site):
    """any b/bl within +-16 KB that lands on site+4 (inside the patched pair)?"""
    for a in range(max(0, site - 0x4000), site + 0x4000, 4):
        w = struct.unpack_from('<I', img, a)[0]
        if (w >> 28) != 0xF and (w & 0x0E000000) == 0x0A000000:
            off = w & 0xFFFFFF
            if off & 0x800000: off -= 0x1000000
            if a + 8 + 4 * off == site + 4: return a
    return None


def jump_main(name, tag, off):
    """asm jumping to main + off through an rtld-relocated data word (no absolute address in text, which rtld cannot
    relocate); every register, the flags and lr are preserved. -> (text lines, .data.hookret lines)"""
    lab = '%s_%s' % (name, tag)
    return (['    sub     sp, sp, #4', '    push    {r0}', '    ldr     r0, .L%soff' % lab, '.L%spc:' % lab,
             '    add     r0, pc, r0', '    ldr     r0, [r0]', '    str     r0, [sp, #4]', '    pop     {r0, pc}',
             '.L%soff: .word %s - (.L%spc + 8)' % (lab, lab, lab)],
            ['%s: .word %s' % (lab, main_ref(off))])


def trampoline(img, name, site):
    """asm for one hook: call name_c(regs); nonzero -> return to the caller with the saved r0/r1 (entry hook) or
    jump to MID_EXIT[name] (mid-function hook)."""
    out = ['    .global %s_tramp' % name, '    .hidden %s_tramp' % name, '    .hidden %s_c' % name,
           '    .align 2', '%s_tramp:' % name,
           '    push    {r0-r5, r12, lr}', '    vpush   {d0-d7}', '    add     r0, sp, #64',
           '    bl      %s_c' % name, '    cmp     r0, #0', '    vpop    {d0-d7}',
           '    pop     {r0-r5, r12, lr}', '    bxne    lr']
    if name in REPLACE_HOOKS:
        return '\n'.join(out[:-1] + ['    bx      lr'])
    lits, data = [], []
    if name in MID_EXIT:
        out[-1] = '    bne     .L%s_exit' % name
        t, d = jump_main(name, 'exit', MID_EXIT[name])
        lits += ['.L%s_exit:' % name] + t
        data += d
    # Forge plugin: the two words are not replayed here but by Forge's original, which forge_plugin.c has written to
    # name_ret: at a function's entry that runs the function (and an earlier hook of another plugin), inside one its
    # two words and then site + 8 (forge_own_tail: sites whose words read pc keep this replay, as Forge's copy of
    # them would read the wrong pc)
    own = not FORGE or forge_own_tail(img, site)
    for k in range(2 if own else 0):
        a = site + 4 * k
        w = struct.unpack_from('<I', img, a)[0]
        if (w & 0xFF000000) == 0xEB000000:          # bl (AL): called through ip, free at a call (AAPCS)
            off = w & 0xFFFFFF
            if off & 0x800000: off -= 0x1000000
            lab = '%s_call%d' % (name, k)
            out += ['    ldr     ip, .L%soff' % lab, '.L%spc:' % lab, '    add     ip, pc, ip', '    ldr     ip, [ip]',
                    '    blx     ip']
            lits.append('.L%soff: .word %s - (.L%spc + 8)' % (lab, lab, lab))
            data.append('%s: .word %s' % (lab, main_ref(a + 8 + 4 * off)))
        elif is_ldr_pc_lit(w):
            imm = w & 0xFFF
            val = struct.unpack_from('<I', img, a + 8 + (imm if w & (1 << 23) else -imm))[0]
            lab = '.L%s_lit%d' % (name, k)
            out.append('    ldr     r%d, %s' % ((w >> 12) & 15, lab))
            lits.append('%s: .word 0x%08x' % (lab, val))
        elif displaced_ok(w):
            out.append('    .word   0x%08x' % w)
        else:
            sys.exit('hook %s: instruction %08x at %x cannot be displaced' % (name, w, a))
    t, d = jump_main(name, 'ret', site + 8)          # back to main at site + 8
    if not own: d = ['    .global %s_ret' % name, '    .hidden %s_ret' % name, '%s_ret: .word 0' % name]
    out += t + lits
    out += ['    .pushsection .data.hookret, "aw"', '    .align 2'] + d + data + ['    .popsection']
    return '\n'.join(out)


def word_at(img, a):
    return struct.unpack_from('<I', img, a)[0]


def forge_own_tail(img, site):
    """Forge plugin: a hook whose two words read pc replays them in its trampoline (a site inside a function only)"""
    return any(is_ldr_pc_lit(w) or (w & 0xFF000000) == 0xEB000000 for w in (word_at(img, site), word_at(img, site + 4)))


def is_return(w):
    """bx rN, pop {.., pc}, ldr pc, [sp], #4 (AL): where a function may end"""
    return (w & 0xFFFFFFF0) == 0xE12FFF10 or (w & 0xFFFF8000) == 0xE8BD8000 or w == 0xE49DF004


def bl_targets(img):
    """every b / bl target in main's text: function entries as far as direct calls tell"""
    out = set()
    for a in range(0, MAIN_TEXT_END, 4):
        w = word_at(img, a)
        if (w >> 24) & 0xF == 0xB and w >> 28 != 0xF:
            off = w & 0xFFFFFF
            if off & 0x800000: off -= 0x1000000
            out.add(a + 8 + 4 * off)
    return out


def pc_loaded(img, a):
    """a word that an ldr / vldr reads pc-relative (literal pool data, not code)"""
    for u in range(max(0, a - 0x1000), a, 4):
        w = word_at(img, u)
        if is_ldr_pc_lit(w):
            imm = w & 0xFFF
            if u + 8 + (imm if w & (1 << 23) else -imm) == a: return True
        elif (w & 0xFF3F0E00) == 0xED1F0A00 and u + 8 + (4 * (w & 0xFF) if w & (1 << 23) else -4 * (w & 0xFF)) in (a, a - 4):
            return True
    return False


def forge_anchors(img, uses, windows, entries):
    """Forge plugin on MHGU Recomp: a pass-through hook near each literal's user. MHGU Recomp runs main compiled ahead
    of time, where a literal is a constant: a Forge hook inside a function makes it run that function in its
    interpreter, which reads the literal from memory. (On an emulator the hook changes nothing.) The hook's two
    words must be movable (displaced_ok), not a branch target (its second word becomes an address), not literal pool
    data, not a function entry, and in the user's function (no return or call target between them). windows:
    [(start, end)] already taken by the hooks. Returns [anchor address], one per function as far as the rules tell."""
    anchors = []

    def same_fn(a, b):
        lo, hi = min(a, b), max(a, b)
        return not any(x in entries for x in range(lo + 4, hi + 4, 4)) and \
            not any(is_return(word_at(img, x)) for x in range(lo, hi, 4))

    for use in uses:
        if any(same_fn(h, use) and abs(h - use) < 0x400 for h in anchors): continue
        for d in sorted(range(-64, 68, 4), key=lambda d: (abs(d), d > 0)):
            h = use + d
            if h in entries or is_return(word_at(img, h - 4)) or word_at(img, h - 4) == 0: continue
            if not all(displaced_ok(word_at(img, h + 4 * k)) for k in range(2)) or branch_into(img, h) is not None: continue
            if pc_loaded(img, h) or pc_loaded(img, h + 4): continue
            if any(h < e and s < h + 8 for s, e in windows): continue
            if not same_fn(h, use): continue
            anchors.append(h)
            windows.append((h, h + 8))
            break
        else:
            sys.exit('literal user %x: no place for its anchor hook (Forge plugin build)' % use)
    return anchors


def forge_tables_asm(img, lits, words):
    """forge_tables.S (forge_plugin.c): the hooks, the literal patches and their anchors, with the anchors' stubs"""
    entries = bl_targets(img)
    if len({n for n, _ in HOOKS}) != len(HOOKS) or len({s for _, s in HOOKS}) != len(HOOKS): sys.exit('forge: a hook twice')
    for name, site in HOOKS:
        if name not in REPLACE_HOOKS and forge_own_tail(img, site) and site in entries:
            sys.exit('hook %s: its words read pc at a function entry: no trampoline can replay them there' % name)
    windows = [(s, s + 8) for _, s in HOOKS]
    for site, _, _ in words:
        if any(s <= site < e for s, e in windows): sys.exit('word patch %x: inside a hook\'s two words' % site)
    anchors = forge_anchors(img, [use for _, use, _, _, _ in lits], windows, entries)
    out = ['    .section .data.forge, "aw"', '    .align 2']

    def table(sym, rows):
        out.extend(['    .global %s' % sym, '    .hidden %s' % sym, '%s:' % sym] +
                   ['    .word %s' % ', '.join(r) for r in rows] +
                   ['    .global %s_n' % sym, '    .hidden %s_n' % sym, '%s_n: .word %d' % (sym, len(rows))])

    table('forge_hooks', [(main_ref(site), '%s_tramp' % name,
                           '0' if name in REPLACE_HOOKS or forge_own_tail(img, site) else '%s_ret' % name)
                          for name, site in HOOKS] + [(main_ref(EQUIP_SIZE_FN), 'equip_size_forge', 'equip_size_gu')])
    table('forge_lits', [(main_ref(lit), main_ref(use + 8), '%s + %d' % (sym, delta), '0x%08x' % old)
                         for lit, use, sym, delta, old in lits])
    table('forge_anchors', [(main_ref(h), 'anchor_%x' % h, 'anchor_%x_orig' % h) for h in anchors])
    table('forge_eqsize', [(main_ref(site + 4), str(reg or 0)) for site, reg in EQUIP_SIZE_CALLS])
    for h in anchors:   # Forge's original of the anchor: its two words, then h + 8
        out += ['    .text', '    .align 2', 'anchor_%x:' % h, '    sub     sp, sp, #4', '    push    {r0}',
                '    ldr     r0, .Lanchor_%x_off' % h, '.Lanchor_%x_pc:' % h, '    add     r0, pc, r0',
                '    ldr     r0, [r0]', '    str     r0, [sp, #4]', '    pop     {r0, pc}',
                '.Lanchor_%x_off: .word anchor_%x_orig - (.Lanchor_%x_pc + 8)' % (h, h, h),
                '    .data', '    .align 2', 'anchor_%x_orig: .word 0' % h]
    return '\n'.join(out) + '\n', anchors


def forge_link(objs, elf):
    """Forge plugin: link (no hook entry window, no DT_INIT: forge_onInit runs module_init), check the imports, write
    FORGE_NRO; returns the symbols"""
    run('ld.lld', '-shared', '-T', os.path.join(HERE, 'link.ld'), '--hash-style=sysv', '-z', 'norelro',
        '-z', 'max-page-size=0x1000', '-o', elf, *objs)
    und = {l.split()[-1] for l in run('llvm-nm', '-u', elf).splitlines() if l.strip()}
    if not und <= FORGE_IMPORTS: sys.exit('Forge plugin build: imports Forge does not provide: %s' % (und - FORGE_IMPORTS))
    exp = {l.split()[-1] for l in run('llvm-nm', '-D', '--defined-only', elf).splitlines() if l.strip()}
    if not {'forge_onLoad', 'forge_onInit'} <= exp: sys.exit('Forge plugin build: forge_onLoad / forge_onInit not exported')
    neon_check(elf)
    open(os.path.join(OUT, FORGE_NRO), 'wb').write(nso.elf2nro(open(elf, 'rb').read()))
    syms = {}
    for line in run('llvm-nm', elf).splitlines():
        p = line.split()
        if len(p) == 3: syms[p[2]] = int(p[0], 16)
    return syms


def hookwin_asm(entries, windows):
    """the hook entry window: `b name_tramp` at each entry's offset, the rest zero (never executed)"""
    out = ['    .section .hookwin, "ax"', '    .arm', '    .global __hookwin', '    .hidden __hookwin',
           '    .balign 4', '__hookwin:']
    for off, name in sorted(entries):
        out += ['    .org __hookwin + 0x%x' % off, '    b       %s_tramp' % name]
    out.append('    .org __hookwin + 0x%x' % (windows * HOOKWIN_SPAN))
    return '\n'.join(out) + '\n'


def modsave_quests_h(stub=False):
    """savefile.c: the quest list indexes that are the mod's and their quests (tools/modsave.py quest_bits, the same
    table the Python reference and the installer use). stub: no quest, for a compile without GU's files (the list
    needs GU's quest_group: tools/ci_compile.py)"""
    if stub:
        return '#pragma once\n#define MS_QUEST_N 0u\n#define MS_QUESTS { { 0xFFFFFFFFu, 0u } }\n'
    sys.path.insert(0, os.path.join(ROOT, 'tools'))
    import modsave
    q = modsave.quest_bits()
    return ('/* modsave_quests.h: generated by module/build.py from tools/modsave.py quest_bits() -- do not edit */\n'
            '#pragma once\n#define MS_QUEST_N %du\n#define MS_QUESTS { %s }\n'
            % (len(q), ', '.join('{ %du, %du }' % (i, x) for i, x in q)))


def check_data_pool():
    """every data file (monsters', shared packages': alloc.data_entries) must fit the module's pool (port.c load: each
    rounded up to 16 B). One that does not is refused at run time with only a log line, and its monster then runs on its
    donor's manifest. A file not built yet counts 0: tools/release.py and the install step ask for all of them"""
    used = 0
    for m in alloc.data_entries():
        p = os.path.join(paths.gen(m['name']), m['name'] + '.bin')
        used += (os.path.getsize(p) + 15) & ~15 if os.path.exists(p) else 0
    if used > alloc.DATA_POOL:
        sys.exit('data files: %d bytes do not fit the module\'s pool of %d: raise tools/alloc.py DATA_POOL' % (used, alloc.DATA_POOL))
    print('data files: %d of %d bytes' % (used, alloc.DATA_POOL))


def main():
    os.makedirs(OUT, exist_ok=True)
    img = open(MAIN_IMG, 'rb').read()
    inc = []
    for name, site in HOOKS:
        hit = branch_into(img, site)
        if hit is not None: sys.exit('hook %s: branch at %x targets %x (inside the patch)' % (name, hit, site + 4))
        f = plugin_checked(site, 4)
        if f is not None:
            sys.exit('hook %s at %x: inside the first 0x%x bytes of %x, checked by a Forge plugin (PLUGIN_CHECKED)'
                     % (name, site, PLUGIN_CHECKED[f], f))
        inc.append(trampoline(img, name, site))
    open(os.path.join(OUT, 'hooks.inc'), 'w').write('\n'.join(inc) + '\n' + equip_size_asm())
    open(os.path.join(OUT, 'layout.inc'), 'w').write('    .equ MAIN_GAP, 0x%x\n    .equ PORT_FORGE, %d\n' % (MAIN_GAP, FORGE))
    open(os.path.join(OUT, 'tables.S'), 'w').write(reg_tables_asm(img))
    errs = alloc.check()
    if errs: sys.exit('allocations.toml:\n  ' + '\n  '.join(errs))
    errs = actions.check()   # each port's AI action list (tools/nextact.py), kept with its AI table
    if errs: sys.exit('actions.toml:\n  ' + '\n  '.join(errs))
    check_data_pool()
    open(os.path.join(OUT, 'alloc.h'), 'w').write(alloc.header())
    open(os.path.join(OUT, 'frenzy_data.h'), 'w', encoding='utf-8').write(frenzy4u.header())   # 4U numbers, gitignored
    open(os.path.join(OUT, 'modsave_quests.h'), 'w').write(modsave_quests_h())
    open(os.path.join(OUT, 'port_monsters.c'), 'w').write(monsters_c())
    open(os.path.join(OUT, 'gear_hooks.inc'), 'w').write(           # gear.c: one wrapper per table class hook
        ''.join('GEAR_HOOK(%s)\n' % l.split()[0] for l in open(_GEAR_HOOKS) if l.strip()))

    mods = [os.path.join(paths.monster(p), 'module') for p in alloc.packages()]   # once per package
    incs = ['-I', OUT, '-I', HERE] + [a for d in mods for a in ('-I', d)]
    srcs = [os.path.join(HERE, f) for f in ('crt0.S', 'main.c', 'util.c', 'port.c', 'quest.c', 'items.c', 'gear.c',
                                            'notes.c', 'stage_alias.c', 'bgm.c', 'icons.c', 'save.c',
                                            'modsave.c', 'savefile.c', 'b0gate.c', 'shell.c', 'efx.c',
                                            'shellswap.c', 'nextact.c', 'frenzy.c', 'wystone.c',
                                            'wystone_ui.c', 'se4u.c', 'itembox.c', 'equipbox.c', 'apex_tab.c')]
    for d in mods:                                     # every registered monster's code, registry order
        srcs += sorted(glob.glob(os.path.join(d, '*.c')))
    srcs += [os.path.join(OUT, 'port_monsters.c'), os.path.join(OUT, 'tables.S')]
    tables = dict({t[0]: t[1] for t in REG_TABLES}, **NOTES_TABLES)
    lits = []                                          # (literal, user, table symbol, delta, old literal)
    for lit, use, sym in LIT_PATCHES:
        old = struct.unpack_from('<I', img, lit)[0]
        delta = (use + 8 + old - tables[sym]) & 0xFFFFFFFF   # the code may address table + delta
        if delta > 0x10: sys.exit('literal %x: expected %s (+small), got target %x' % (lit, sym, use + 8 + old))
        lits.append((lit, use, sym, delta, old))
    words = WORD_PATCHES + item_patches(img) + item_box_patches(img) + equip_box_patches(img)
    for site, old, new in words:
        if struct.unpack_from('<I', img, site)[0] != old: sys.exit('word patch %x: unexpected original' % site)
    if FORGE:
        asm, anchors = forge_tables_asm(img, lits, words)
        open(os.path.join(OUT, 'forge_tables.S'), 'w').write(asm)
        srcs += [os.path.join(HERE, 'forge_plugin.c'), os.path.join(OUT, 'forge_tables.S')]
    objs = [os.path.join(OUT, os.path.basename(path) + '.o') for path in srcs]
    with concurrent.futures.ThreadPoolExecutor(os.cpu_count()) as ex:   # run()'s exit comes out in source order
        list(ex.map(lambda path, o: run('clang', *CFLAGS, *EXTRA_DEFINES, *incs, '-c', path, '-o', o), srcs, objs))
    elf = os.path.join(OUT, 'subsdk1.elf')
    if FORGE:
        syms = forge_link(objs, elf)
        recs = b''.join(struct.pack('>IH', site + 0x100, 4) + struct.pack('<I', new) for site, _, new in words)
        open(os.path.join(OUT, MAIN_BUILD_ID + '.ips'), 'wb').write(b'IPS32' + recs + b'EEOF')
        with open(os.path.join(OUT, 'symbols.txt'), 'w') as f:   # (module offsets: its base is Forge's choice)
            for k, v in sorted(syms.items(), key=lambda kv: kv[1]):
                f.write('%08x %s\n' % (v, k))
        print('built %s: %d hooks, %d literal patches, %d anchors; the IPS has the %d word patches' % (
            FORGE_NRO, len(HOOKS) + 1, len(lits), len(anchors), len(words)))
        return
    win_src, win_obj = os.path.join(OUT, 'hookwin.S'), os.path.join(OUT, 'hookwin.S.o')

    def link(entries):
        """write the entry window (entries: [(window offset, hook name)]) and link; returns the symbols"""
        open(win_src, 'w').write(hookwin_asm(entries, windows))
        run('clang', *CFLAGS, *incs, '-c', win_src, '-o', win_obj)
        run('ld.lld', '-shared', '-T', os.path.join(HERE, 'link.ld'), '--hash-style=sysv', '-z', 'norelro',
            '-z', 'max-page-size=0x1000', '-init=module_init', '--no-undefined', '-o', elf, *objs, win_obj)
        syms = {}
        for line in run('llvm-nm', elf).splitlines():
            p = line.split()
            if len(p) == 3: syms[p[2]] = int(p[0], 16)
        return syms

    # Hook entries: the patched site is one `add pc, pc, #X << 18` into a window of HOOKWIN_SPAN-spaced stubs
    # (`b name_tramp`), so the jump depends only on MAIN_GAP. Pass 1 places the window, pass 2 fills it.
    windows = 1
    while True:
        syms = link([])
        win = syms['__hookwin']
        entries, used = [], set()
        for name, site in HOOKS + EQUIP_SIZE_HOOKS:
            off = (site + 8 - MAIN_GAP - win) % HOOKWIN_SPAN
            k = 0
            while (off + k * HOOKWIN_SPAN) in used: k += 1          # two sites with the same residue: next window
            off += k * HOOKWIN_SPAN
            used.add(off)
            entries.append((off, name, site))
        if max(e[0] for e in entries) < windows * HOOKWIN_SPAN: break
        windows += 1
    syms2 = link([(off, name) for off, name, _ in entries])
    for k in [n + '_tramp' for n, _ in HOOKS + EQUIP_SIZE_HOOKS] + ['__hookwin']:
        if syms2[k] != syms[k]: sys.exit('hook entry window: %s moved between the two links' % k)
    syms = syms2
    neon_check(elf)
    data = nso.elf2nso(open(elf, 'rb').read())
    open(os.path.join(OUT, 'subsdk1'), 'wb').write(data)

    # IPS32: offsets are NSO image offsets + 0x100 (header), as in Atmosphere/Ryujinx
    recs = b''
    for off, name, site in entries:
        delta = MAIN_GAP + win + off - (site + 8)
        x = delta // HOOKWIN_SPAN
        if delta % HOOKWIN_SPAN or not 0 < x < 256: sys.exit('hook %s: entry delta %#x not encodable' % (name, delta))
        patch = struct.pack('<I', 0xE28FF700 | x)           # add pc, pc, #(x ror 14) = x << 18
        recs += struct.pack('>IH', site + 0x100, len(patch)) + patch
    for lit, use, sym, delta, old in lits:
        new = (MODULE_BASE + syms[sym] - MAIN_BASE + delta - (use + 8)) & 0xFFFFFFFF
        recs += struct.pack('>IH', lit + 0x100, 4) + struct.pack('<I', new)
    for site, old, new in words:
        recs += struct.pack('>IH', site + 0x100, 4) + struct.pack('<I', new)
    p = 0
    while p < len(recs):                               # every patched byte, hooks or not, off the plugins' checks
        off, size = struct.unpack_from('>IH', recs, p); p += 6 + size
        f = plugin_checked(off - 0x100, size)
        if f is not None:
            sys.exit('IPS record %x (+%d): inside the first 0x%x bytes of %x, checked by a Forge plugin (PLUGIN_CHECKED)'
                     % (off - 0x100, size, PLUGIN_CHECKED[f], f))
    open(os.path.join(OUT, MAIN_BUILD_ID + '.ips'), 'wb').write(b'IPS32' + recs + b'EEOF')

    with open(os.path.join(OUT, 'symbols.txt'), 'w') as f:
        for k, v in sorted(syms.items(), key=lambda kv: kv[1]):
            f.write('%08x %08x %s\n' % (MODULE_BASE + v, v, k))
    open(os.path.join(OUT, 'defines.txt'), 'w').write(' '.join(EXTRA_DEFINES) + '\n')   # tools/release.py: none
    ui_icons.build(OUT)                                # the icon atlases (romfs nativeNX/mhgu_de, icons.c)
    se4u.build(OUT)                                    # 4U's sounds GU lacks (romfs nativeNX/mhgu_de, se4u.c)
    print('built', len(data), 'bytes; hooks', ', '.join('%s@%x' % h for h in HOOKS))
    for k in ('g_init_magic', 'g_hook_count'):
        if k in syms: print('  %s = 0x%x' % (k, MODULE_BASE + syms[k]))

    if sys.argv[1:] == ['install']:
        install()


def install():
    """exefs + every data file (monsters' and shared packages', always: gear and item IDs depend on all of them) + the
    selected monsters' assets"""
    ex = os.path.join(MOD_DIR, 'exefs')
    os.makedirs(ex, exist_ok=True)
    for f in ('subsdk1', MAIN_BUILD_ID + '.ips'):
        shutil.copy(os.path.join(OUT, f), os.path.join(ex, f))
    dst = os.path.join(MOD_DIR, 'romfs')
    shutil.rmtree(dst, ignore_errors=True)
    os.makedirs(os.path.join(dst, 'nativeNX', 'mhgu_de'))
    for m in alloc.data_entries():
        src = os.path.join(paths.gen(m['name']), m['name'] + '.bin')
        if not os.path.exists(src): sys.exit('no data file %s: run %s' % (src, os.path.join(
            paths.package_dir(alloc.package(m)), 'build.py')))
        shutil.copy(src, os.path.join(dst, 'nativeNX', 'mhgu_de'))
    for name in ui_icons.FILES + se4u.FILES:
        shutil.copy(os.path.join(OUT, name), os.path.join(dst, 'nativeNX', 'mhgu_de'))
    sel = os.environ.get('PORT_ASSETS', 'all')          # package names (an entry name selects its package; a monster
    names = alloc.packages() if sel == 'all' else [] if sel == 'none' else \
        list(dict.fromkeys(paths.package(n) for n in sel.split(',')))   # brings the maps it requires)
    names = list(dict.fromkeys(r for n in names for r in paths.requires(n) + [n]))
    owner = {}
    for name in names:                                 # packages never ship the same RomFS path
        src = os.path.join(paths.package_dir(name), 'romfs')
        for d, _, files in os.walk(src):
            for f in files:
                rel = os.path.relpath(os.path.join(d, f), src)
                if rel in owner: sys.exit('RomFS path %s shipped by both %s and %s' % (rel, owner[rel], name))
                owner[rel] = name
                os.makedirs(os.path.join(dst, os.path.dirname(rel)), exist_ok=True)
                shutil.copy(os.path.join(d, f), os.path.join(dst, rel))
    print('installed into %s: data of %s, assets of %s' % (MOD_DIR, ', '.join(m['name'] for m in MONSTERS),
                                                           ', '.join(names) or 'none'))
    if os.path.isdir(LEGACY_DIR):
        shutil.rmtree(LEGACY_DIR)
        print('removed %s (the mod before 2.0.0)' % LEGACY_DIR)


if __name__ == '__main__':
    main()

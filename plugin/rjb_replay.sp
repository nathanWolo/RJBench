// rjb_replay.sp - RJBench replay and timing plugin
//
// Plays per-tick input files on a TF2 puppet bot. For each run it can log the
// bot's exact state every tick and, when a finish volume is given, report how
// many ticks the run took to reach it.
//
// The job is read from tf/addons/sourcemod/data/rjb/job.cfg (KeyValues), or from the
// file in that folder named by the server launch option -rjbjob <file>, so that several
// servers can run side by side, each with its own job:
//
//   "job"
//   {
//       "out"          "name"         // results go to data/rjb/out/<out>_summary.txt
//                                     // and, if "log" is 1, <out>_t<run>.log
//       // Either one input file repeated "trials" times ...
//       "input"        "inputs.txt"   // file in data/rjb/, one line per tick:
//       "trials"       "10"           //   buttons forwardmove sidemove upmove pitch yaw
//       // ... or a batch of different input files, one run each:
//       "batch"        "0"            // number of files; 0 = use "input"/"trials"
//       "batch_prefix" "batch"        // run i plays <batch_prefix>_<i, 4 digits>.txt
//
//       "reload"       "0"            // 1 = reload the map before every run, so map
//                                     // timers start from the same state each time
//       "log"          "1"            // 1 = write the per-tick state log for each run
//       "team"         "red"          // "red" or "blue"; many jump maps are built for blue
//       "start_pos"    "x y z"        // optional; default = where the bot first spawns
//       "start_ang"    "pitch yaw"
//       "start_vel"    "x y z"        // optional; the bot is placed at start_pos with this
//                                     // velocity on the tick the run begins (for probing
//                                     // from mid-air or mid-run states)
//       "finish_mins"  "x y z"        // optional finish volume; a run ends on the first
//       "finish_maxs"  "x y z"        // tick the bot's origin is inside it
//       "settle"       "133"          // idle ticks between the reset and the first input
//       "gap"          "200"          // idle ticks after a run (lets rockets clear)
//       "timescale"    "1"            // host_timescale during the job
//       "health_reset" "1"            // 1 = set health to 200 every tick
//       "quit"         "1"            // quit the server when the job is done
//   }
//
// Every run starts from the same bot state as the first run after a server launch: the
// resupply zone's cooldown and the gravity scale are set back to the values that run had,
// and the zone's later refills come on the ticks they come on in that run
// (see RecordPlayerState and AlignRegenTime).
//
// A run's time is the number of inputs applied before the bot's origin is first
// inside the finish volume. Floats in the logs are raw IEEE-754 bit patterns
// (hex), so two logs match only if every value is identical to the last bit.

#include <sourcemod>
#include <sdktools>
#include <tf2>
#include <tf2_stocks>

#pragma semicolon 1
#pragma newdecls required

#define DATA_DIR    "data/rjb"
#define ALIGN_TICK  400    // the first run after a map load is prepared from this server tick
#define PRE_TICKS   66     // ticks between the respawn and the teleport to the start state
#define INPUT_COLS  6      // buttons, forwardmove, sidemove, upmove, pitch, yaw
#define PLAY_HEALTH 200

public Plugin myinfo =
{
	name = "RJBench replay",
	author = "RJBench",
	description = "Plays per-tick input files on a puppet bot, logs exact state and times runs",
	version = "0.5.2",
	url = ""
};

enum RunState
{
	State_Idle,
	State_Pending,
	State_WaitBot,
	State_WaitRound,
	State_Settle,
	State_Play,
	State_Gap
};

RunState g_State = State_Idle;
bool g_JobActive = false;   // stays true across the map reloads of a "reload" job
int g_Bot = 0;
ArrayList g_Inputs;

// Job settings.
char g_OutName[PLATFORM_MAX_PATH];
char g_InputName[PLATFORM_MAX_PATH];
char g_BatchPrefix[PLATFORM_MAX_PATH];
int g_Trials = 1;
bool g_Batch = false;
bool g_Reload = false;
bool g_LogTicks = true;
int g_SettleTicks = 133;
int g_GapTicks = 200;
bool g_QuitWhenDone = true;
bool g_HealthReset = true;
float g_Timescale = 1.0;
TFTeam g_Team = TFTeam_Red;
bool g_HaveStart = false;
float g_StartPos[3];
float g_StartAng[3];
bool g_HaveStartVel = false;
float g_StartVel[3];
bool g_HaveFinish = false;
float g_FinishMins[3];
float g_FinishMaxs[3];

// Run state.
int g_Trial = 0;
int g_Counter = 0;
int g_StableTicks = 0;
int g_PlayIndex = 0;
int g_PlayStartMs = 0;
int g_PlayStartTick = 0;
bool g_RoundOk = true;
bool g_Finished = false;
float g_MinDist = 0.0;
char g_TrialInput[PLATFORM_MAX_PATH];
File g_Log = null;
File g_Summary = null;
char g_JobFile[96];

// Bot state recorded by the first run of a launch and set back by every later run.
Handle g_GetNextRegenTime = null;   // CTFPlayer::GetNextRegenTime(), found by its symbol
Handle g_SetNextRegenTime = null;   // CTFPlayer::SetNextRegenTime(float)
bool g_HaveFreshState = false;
int g_FreshTick = 0;                // server tick at which the first run recorded it
int g_FreshRegenTicks = 0;          // ticks until a resupply zone may refill the bot
float g_FreshGravity = 0.0;         // m_flGravity; 0 means the default of 1
bool g_AlignRegen = false;          // this run's refills follow the first run's clock
int g_TickShift = 0;                // this run's ticks after the first run's
float g_LastRegenTime = 0.0;        // the bot's next regenerate time as last seen or set
int g_RegenAligned = 0;
int g_RegenUnmatched = 0;

public void OnPluginStart()
{
	GetCommandLineParam("-rjbjob", g_JobFile, sizeof(g_JobFile), "job.cfg");
	g_Inputs = new ArrayList(INPUT_COLS);
	HookEvent("player_spawn", Event_PlayerSpawn);

	// The resupply zone's cooldown is a CTFPlayer member with no netprop or datamap
	// entry, so it is read and written through its accessors, found by symbol.
	StartPrepSDKCall(SDKCall_Player);
	PrepSDKCall_SetSignature(SDKLibrary_Server, "@_ZN9CTFPlayer16GetNextRegenTimeEv", 0);
	PrepSDKCall_SetReturnInfo(SDKType_Float, SDKPass_Plain);
	g_GetNextRegenTime = EndPrepSDKCall();
	StartPrepSDKCall(SDKCall_Player);
	PrepSDKCall_SetSignature(SDKLibrary_Server, "@_ZN9CTFPlayer16SetNextRegenTimeEf", 0);
	PrepSDKCall_AddParameter(SDKType_Float, SDKPass_Plain);
	g_SetNextRegenTime = EndPrepSDKCall();
}

public void OnMapStart()
{
	g_State = State_Idle;
	g_Bot = 0;
}

public void OnConfigsExecuted()
{
	char path[PLATFORM_MAX_PATH];
	BuildPath(Path_SM, path, sizeof(path), "%s/%s", DATA_DIR, g_JobFile);
	if (g_JobActive || FileExists(path))
	{
		// An empty server does not advance its tick counter, so the job has to
		// be kicked off by a timer; the bot it creates gets the ticks going.
		g_State = State_Pending;
		CreateTimer(1.0, Timer_Begin, _, TIMER_FLAG_NO_MAPCHANGE);
	}
}

Action Timer_Begin(Handle timer)
{
	if (g_State == State_Pending)
	{
		StartJob();
	}
	return Plugin_Stop;
}

public void OnClientDisconnect(int client)
{
	if (client == g_Bot)
	{
		g_Bot = 0;
	}
}

void Event_PlayerSpawn(Event event, const char[] name, bool dontBroadcast)
{
	int client = GetClientOfUserId(event.GetInt("userid"));
	if (g_LogTicks && client > 0 && IsFakeClient(client) && g_Summary != null && g_State != State_Play)
	{
		Summary("bot spawned at tick %d (state %d)", GetGameTickCount(), view_as<int>(g_State));
	}
}

// ---------------------------------------------------------------------------
// Job setup
// ---------------------------------------------------------------------------

bool ParseFloats(const char[] text, float[] values, int count)
{
	char parts[3][40];
	if (ExplodeString(text, " ", parts, count, sizeof(parts[])) != count)
	{
		return false;
	}
	for (int i = 0; i < count; i++)
	{
		values[i] = StringToFloat(parts[i]);
	}
	return true;
}

bool ReadJob()
{
	char path[PLATFORM_MAX_PATH];
	BuildPath(Path_SM, path, sizeof(path), "%s/%s", DATA_DIR, g_JobFile);

	KeyValues kv = new KeyValues("job");
	if (!kv.ImportFromFile(path))
	{
		delete kv;
		return false;
	}

	char buf[128];
	kv.GetString("out", g_OutName, sizeof(g_OutName), "run");
	kv.GetString("input", g_InputName, sizeof(g_InputName));
	kv.GetString("batch_prefix", g_BatchPrefix, sizeof(g_BatchPrefix), "batch");
	int batch = kv.GetNum("batch", 0);
	g_Batch = batch > 0;
	g_Trials = g_Batch ? batch : kv.GetNum("trials", 1);
	g_Reload = kv.GetNum("reload", 0) != 0;
	g_LogTicks = kv.GetNum("log", 1) != 0;
	g_SettleTicks = kv.GetNum("settle", 133);
	g_GapTicks = kv.GetNum("gap", 200);
	g_QuitWhenDone = kv.GetNum("quit", 1) != 0;
	g_HealthReset = kv.GetNum("health_reset", 1) != 0;
	g_Timescale = kv.GetFloat("timescale", 1.0);
	kv.GetString("team", buf, sizeof(buf), "red");
	g_Team = StrEqual(buf, "blue", false) ? TFTeam_Blue : TFTeam_Red;

	kv.GetString("start_pos", buf, sizeof(buf));
	g_HaveStart = ParseFloats(buf, g_StartPos, 3);
	g_StartAng[0] = 0.0;
	g_StartAng[1] = 0.0;
	g_StartAng[2] = 0.0;
	float ang[2];
	kv.GetString("start_ang", buf, sizeof(buf));
	if (ParseFloats(buf, ang, 2))
	{
		g_StartAng[0] = ang[0];
		g_StartAng[1] = ang[1];
	}

	kv.GetString("start_vel", buf, sizeof(buf));
	g_HaveStartVel = g_HaveStart && ParseFloats(buf, g_StartVel, 3);

	kv.GetString("finish_mins", buf, sizeof(buf));
	bool haveMins = ParseFloats(buf, g_FinishMins, 3);
	kv.GetString("finish_maxs", buf, sizeof(buf));
	g_HaveFinish = ParseFloats(buf, g_FinishMaxs, 3) && haveMins;

	delete kv;
	return true;
}

void StartJob()
{
	bool resume = g_JobActive;
	char path[PLATFORM_MAX_PATH];

	if (!ReadJob())
	{
		PrintToServer("[rjb] cannot read %s", g_JobFile);
		g_State = State_Idle;
		g_JobActive = false;
		return;
	}

	if (!resume)
	{
		BuildPath(Path_SM, path, sizeof(path), "%s/out", DATA_DIR);
		if (!DirExists(path))
		{
			CreateDirectory(path, 511);
		}
		BuildPath(Path_SM, path, sizeof(path), "%s/out/%s_summary.txt", DATA_DIR, g_OutName);
		delete g_Summary;
		g_Summary = OpenFile(path, "w");
		if (g_Summary == null)
		{
			PrintToServer("[rjb] cannot write %s", path);
			g_State = State_Idle;
			return;
		}
		g_Trial = 0;
		g_JobActive = true;
		g_HaveFreshState = false;

		char map[64];
		GetCurrentMap(map, sizeof(map));
		Summary("job map=%s runs=%d batch=%d reload=%d settle=%d gap=%d timescale=%f team=%s tick_interval=%08X",
			map, g_Trials, g_Batch ? 1 : 0, g_Reload ? 1 : 0, g_SettleTicks, g_GapTicks, g_Timescale,
			g_Team == TFTeam_Blue ? "blue" : "red", GetTickInterval());
		if (g_HaveFinish)
		{
			Summary("finish mins=%f %f %f maxs=%f %f %f",
				g_FinishMins[0], g_FinishMins[1], g_FinishMins[2],
				g_FinishMaxs[0], g_FinishMaxs[1], g_FinishMaxs[2]);
		}
		if (g_GetNextRegenTime == null || g_SetNextRegenTime == null)
		{
			Summary("warning: CTFPlayer::GetNextRegenTime or SetNextRegenTime not found, so runs after the first keep the resupply cooldown the previous run left");
		}
	}

	SetCvarInt("sv_cheats", 1);
	SetCvarInt("tf_allow_server_hibernation", 0);
	SetCvarInt("tf_weapon_criticals", 0);
	SetCvarInt("tf_damage_disablespread", 1);
	SetCvarInt("mp_autoteambalance", 0);
	SetCvarInt("mp_teams_unbalance_limit", 0);
	SetCvarInt("mp_idledealmethod", 0);
	// Round logic freezes players (max speed 1) during pre-round periods, so
	// remove the freeze and the timers that would restart the round mid-job.
	SetCvarInt("mp_enableroundwaittime", 0);
	SetCvarInt("mp_timelimit", 0);
	SetCvarInt("mp_winlimit", 0);
	SetCvarInt("mp_maxrounds", 0);
	ConVar ts = FindConVar("host_timescale");
	if (ts != null)
	{
		ts.SetFloat(g_Timescale);
	}

	if (g_LogTicks)
	{
		Summary("map loaded for run %d, job starts at tick %d", g_Trial, GetGameTickCount());
	}

	g_Counter = 0;
	g_Bot = FindBot();
	if (g_Bot == 0)
	{
		// Run the command now rather than on the next frame, so the bot is
		// created on this exact tick whatever the timescale.
		ServerCommand("bot -team %s -class soldier -name rjb_runner", g_Team == TFTeam_Blue ? "blue" : "red");
		ServerExecute();
	}
	g_State = State_WaitBot;
}

bool LoadTrialInputs()
{
	if (g_Batch)
	{
		FormatEx(g_TrialInput, sizeof(g_TrialInput), "%s_%04d.txt", g_BatchPrefix, g_Trial);
	}
	else
	{
		if (g_Trial > 0 && g_Inputs.Length > 0 && !g_Reload)
		{
			return true;   // same file as the previous run, already loaded
		}
		strcopy(g_TrialInput, sizeof(g_TrialInput), g_InputName);
	}

	char path[PLATFORM_MAX_PATH];
	BuildPath(Path_SM, path, sizeof(path), "%s/%s", DATA_DIR, g_TrialInput);

	g_Inputs.Clear();
	File f = OpenFile(path, "r");
	if (f == null)
	{
		return false;
	}

	char line[256];
	char parts[INPUT_COLS][40];
	bool ok = true;
	while (f.ReadLine(line, sizeof(line)))
	{
		TrimString(line);
		if (line[0] == '\0' || line[0] == '#')
		{
			continue;
		}
		if (ExplodeString(line, " ", parts, INPUT_COLS, sizeof(parts[])) != INPUT_COLS)
		{
			ok = false;
			break;
		}
		any row[INPUT_COLS];
		row[0] = StringToInt(parts[0]);
		for (int i = 1; i < INPUT_COLS; i++)
		{
			row[i] = StringToFloat(parts[i]);
		}
		g_Inputs.PushArray(row);
	}
	delete f;
	return ok && g_Inputs.Length > 0;
}

void SetCvarInt(const char[] name, int value)
{
	ConVar cv = FindConVar(name);
	if (cv != null)
	{
		cv.SetInt(value);
	}
}

int FindBot()
{
	for (int i = 1; i <= MaxClients; i++)
	{
		if (IsClientInGame(i) && IsFakeClient(i) && !IsClientSourceTV(i) && !IsClientReplay(i))
		{
			return i;
		}
	}
	return 0;
}

bool RoundIsStable()
{
	return GameRules_GetRoundState() == RoundState_RoundRunning
		&& GameRules_GetProp("m_bInWaitingForPlayers") == 0;
}

// ---------------------------------------------------------------------------
// Per-tick driver
// ---------------------------------------------------------------------------

public void OnGameFrame()
{
	if (g_AlignRegen && g_Bot != 0)
	{
		AlignRegenTime();
	}
	switch (g_State)
	{
		case State_WaitBot:
		{
			g_Counter++;
			if (g_Bot == 0)
			{
				g_Bot = FindBot();
			}
			if (g_Bot != 0 && IsClientInGame(g_Bot) && g_Counter > 66)
			{
				// End the "waiting for players" period now; it restarts the round.
				SetCvarInt("mp_waitingforplayers_cancel", 1);
				g_State = State_WaitRound;
				g_Counter = 0;
				g_StableTicks = 0;
			}
			else if (g_Counter > 2000)
			{
				Fail("bot never joined");
			}
		}
		case State_WaitRound:
		{
			// Start only once the round has been running, outside the waiting
			// period, for 200 consecutive ticks, and not before ALIGN_TICK, so
			// the first run after every map load starts on the same server tick.
			g_Counter++;
			if (RoundIsStable())
			{
				g_StableTicks++;
			}
			else
			{
				g_StableTicks = 0;
			}
			if (g_StableTicks >= 200 && GetGameTickCount() >= ALIGN_TICK)
			{
				if (g_LogTicks)
				{
					Summary("round stable at tick %d after %d ticks of waiting", GetGameTickCount(), g_Counter);
				}
				g_State = State_Settle;
				g_Counter = 0;
			}
			else if (g_Counter > 6000)
			{
				Summary("round state %d waiting=%d", view_as<int>(GameRules_GetRoundState()),
					GameRules_GetProp("m_bInWaitingForPlayers"));
				Fail("round never became stable");
			}
		}
		case State_Settle:
		{
			if (g_Bot == 0)
			{
				Fail("bot left");
				return;
			}
			int c = g_Counter++;
			if (c == 0)
			{
				if (!LoadTrialInputs())
				{
					Summary("cannot load inputs %s", g_TrialInput);
					Fail("cannot load inputs");
					return;
				}
				if (TF2_GetClientTeam(g_Bot) != g_Team)
				{
					ChangeClientTeam(g_Bot, view_as<int>(g_Team));
				}
				if (TF2_GetPlayerClass(g_Bot) != TFClass_Soldier)
				{
					TF2_SetPlayerClass(g_Bot, TFClass_Soldier);
				}
				TF2_RespawnPlayer(g_Bot);
			}
			else if (c == PRE_TICKS)
			{
				if (!IsPlayerAlive(g_Bot))
				{
					Fail("bot is not alive after respawn");
					return;
				}
				if (!g_HaveStart)
				{
					float ang[3];
					GetClientAbsOrigin(g_Bot, g_StartPos);
					GetClientEyeAngles(g_Bot, ang);
					g_StartAng[0] = 0.0;
					g_StartAng[1] = ang[1];
					g_StartAng[2] = 0.0;
					g_HaveStart = true;
				}
				if (g_Trial == 0)
				{
					Summary("start pos=%08X %08X %08X (%f %f %f) ang=%f %f",
						g_StartPos[0], g_StartPos[1], g_StartPos[2],
						g_StartPos[0], g_StartPos[1], g_StartPos[2],
						g_StartAng[0], g_StartAng[1]);
				}
				float zero[3];
				if (g_HaveFreshState)
				{
					RestorePlayerState();
				}
				else
				{
					RecordPlayerState();
				}
				if (g_LogTicks)
				{
					Summary("run %d player state at tick %d: regen_ticks=%d gravity=%08X",
						g_Trial, GetGameTickCount(), RegenTicksLeft(), GetEntityGravity(g_Bot));
				}
				ResetMovers();
				TF2_RegeneratePlayer(g_Bot);
				TeleportEntity(g_Bot, g_StartPos, g_StartAng, zero);
			}
			else if (c == PRE_TICKS + g_SettleTicks)
			{
				if (g_HaveStartVel)
				{
					// Place the bot exactly, with its velocity, on the tick the run begins.
					TeleportEntity(g_Bot, g_StartPos, g_StartAng, g_StartVel);
				}
				BeginPlay();
			}
		}
		case State_Gap:
		{
			if (g_Counter == 0)
			{
				ResetMapLogic();
			}
			if (++g_Counter >= g_GapTicks)
			{
				NextRun();
			}
		}
	}
}

// Ticks from this one until a resupply zone (func_regenerate) may next refill the bot, 0
// if it may on this tick. A zone refills a player touching it when the player's next
// regenerate time is not after the current time, and then sets that time 3 seconds ahead.
int RegenTicksLeft()
{
	if (g_GetNextRegenTime == null)
	{
		return 0;
	}
	float next = SDKCall(g_GetNextRegenTime, g_Bot);
	float interval = GetTickInterval();
	int now = GetGameTickCount();
	int ticks = RoundToCeil(next / interval) - now;
	if (ticks <= 0)
	{
		return 0;
	}
	// Settle the rounding of the division with the comparison the zone makes.
	while (ticks > 0 && float(now + ticks - 1) * interval >= next)
	{
		ticks--;
	}
	while (float(now + ticks) * interval < next)
	{
		ticks++;
	}
	return ticks;
}

// The first run of a launch records, just before the bot is placed at the start, the
// per-player state that the map sets and a respawn keeps: how many ticks remain of the
// resupply zone's cooldown, and the gravity scale that trigger_gravity sets.
void RecordPlayerState()
{
	g_FreshTick = GetGameTickCount();
	g_FreshRegenTicks = RegenTicksLeft();
	g_FreshGravity = GetEntityGravity(g_Bot);
	g_HaveFreshState = true;
	g_AlignRegen = false;
}

// Every later run sets that state back at the same point, so it meets the resupply zone's
// refills on the same ticks and starts with the same gravity as a run on a fresh launch.
// The cooldown ends half a tick before the refill tick, so the zone's comparison picks
// that tick whatever the rounding of the current time.
void RestorePlayerState()
{
	if (g_SetNextRegenTime != null)
	{
		float next = 0.0;
		if (g_FreshRegenTicks > 0)
		{
			next = (float(GetGameTickCount() + g_FreshRegenTicks) - 0.5) * GetTickInterval();
		}
		SDKCall(g_SetNextRegenTime, g_Bot, next);
		g_LastRegenTime = next;
		g_TickShift = GetGameTickCount() - g_FreshTick;
		g_AlignRegen = g_GetNextRegenTime != null;
		g_RegenAligned = 0;
		g_RegenUnmatched = 0;
	}
	SetEntityGravity(g_Bot, g_FreshGravity);
}

// A zone that refills the bot on tick t sets its next regenerate time to t's time plus
// 3 seconds, in single precision, so whether the next refill comes 200 or 201 ticks later
// depends on how t's time rounds. During the runs after the first, each refill's cooldown
// is set to end on the tick it ends on in the first run's clock, where the same tick of
// the run lies g_TickShift ticks earlier, so later refills also land on the ticks they
// land on after a fresh launch.
void AlignRegenTime()
{
	float next = SDKCall(g_GetNextRegenTime, g_Bot);
	if (next == g_LastRegenTime)
	{
		return;
	}
	g_LastRegenTime = next;
	float interval = GetTickInterval();
	int guess = RoundToNearest((next - 3.0) / interval);
	int tick = -1;
	for (int t = guess - 2; t <= guess + 2; t++)
	{
		if (float(t) * interval + 3.0 == next)
		{
			tick = t;
			break;
		}
	}
	if (tick < 0)
	{
		g_RegenUnmatched++;
		return;
	}
	int freshTick = tick - g_TickShift;
	float freshNext = float(freshTick) * interval + 3.0;
	int refill = freshTick;
	while (float(refill) * interval < freshNext)
	{
		refill++;
	}
	next = (float(refill + g_TickShift) - 0.5) * interval;
	SDKCall(g_SetNextRegenTime, g_Bot, next);
	g_LastRegenTime = next;
	g_RegenAligned++;
}

// Put every func_movelinear back at its first position and set it moving again, so a
// moving platform is in the same place at the same tick of every run, whether the run
// is the first after a server launch or one of many played back to back.
void ResetMovers()
{
	int ent = -1;
	while ((ent = FindEntityByClassname(ent, "func_movelinear")) != -1)
	{
		float pos[3];
		GetEntPropVector(ent, Prop_Data, "m_vecPosition1", pos);
		TeleportEntity(ent, pos, NULL_VECTOR, NULL_VECTOR);
		if (HasEntProp(ent, Prop_Data, "m_flLocalTime"))
		{
			SetEntPropFloat(ent, Prop_Data, "m_flLocalTime", 0.0);
		}
		AcceptEntityInput(ent, "Open");
	}
}

// After a run, undo what the run did to the map: close every door and clear the map's
// logic, so the next run played on this launch starts from the same map state as a run
// on a fresh launch. The gap between runs gives the doors time to shut.
void ResetMapLogic()
{
	int ent = -1;
	while ((ent = FindEntityByClassname(ent, "logic_relay")) != -1)
	{
		AcceptEntityInput(ent, "CancelPending");
	}
	ent = -1;
	while ((ent = FindEntityByClassname(ent, "logic_branch")) != -1)
	{
		SetVariantInt(0);
		AcceptEntityInput(ent, "SetValue");
	}
	ent = -1;
	while ((ent = FindEntityByClassname(ent, "func_door")) != -1)
	{
		AcceptEntityInput(ent, "Close");
	}
}

void NextRun()
{
	g_Trial++;
	if (g_Trial >= g_Trials)
	{
		Finish();
	}
	else if (g_Reload)
	{
		// Reload the map; OnConfigsExecuted picks the job up again.
		char map[64];
		GetCurrentMap(map, sizeof(map));
		g_State = State_Idle;
		ForceChangeLevel(map, "rjb reload");
	}
	else
	{
		g_State = State_Settle;
		g_Counter = 0;
	}
}

void BeginPlay()
{
	delete g_Log;
	g_Log = null;
	if (g_LogTicks)
	{
		char path[PLATFORM_MAX_PATH];
		BuildPath(Path_SM, path, sizeof(path), "%s/out/%s_t%04d.log", DATA_DIR, g_OutName, g_Trial);
		g_Log = OpenFile(path, "w");
		if (g_Log == null)
		{
			Fail("cannot write trial log");
			return;
		}
		LogMapTimers();
	}
	g_PlayIndex = 0;
	g_RoundOk = true;
	g_Finished = false;
	g_MinDist = -1.0;
	g_PlayStartMs = GetSysTickCount();
	g_PlayStartTick = GetGameTickCount();
	g_State = State_Play;
}

// Distance from a point to the finish volume; 0 when inside it.
float DistanceToFinish(const float pos[3])
{
	float sum = 0.0;
	for (int i = 0; i < 3; i++)
	{
		float d = 0.0;
		if (pos[i] < g_FinishMins[i])
		{
			d = g_FinishMins[i] - pos[i];
		}
		else if (pos[i] > g_FinishMaxs[i])
		{
			d = pos[i] - g_FinishMaxs[i];
		}
		sum += d * d;
	}
	return SquareRoot(sum);
}

public Action OnPlayerRunCmd(int client, int &buttons, int &impulse, float vel[3], float angles[3], int &weapon, int &subtype, int &cmdnum, int &tickcount, int &seed, int mouse[2])
{
	if (g_Bot == 0 || client != g_Bot)
	{
		return Plugin_Continue;
	}

	if (g_State == State_Play)
	{
		// The state seen at index i is the state before input i is applied,
		// so index N (one past the last input) is the final state.
		if (!RoundIsStable())
		{
			g_RoundOk = false;
		}
		if (g_HaveFinish)
		{
			float pos[3];
			GetClientAbsOrigin(client, pos);
			float dist = DistanceToFinish(pos);
			if (g_MinDist < 0.0 || dist < g_MinDist)
			{
				g_MinDist = dist;
			}
			if (dist == 0.0)
			{
				g_Finished = true;
			}
		}
		LogState(g_PlayIndex);

		if (!g_Finished && g_PlayIndex < g_Inputs.Length)
		{
			any row[INPUT_COLS];
			g_Inputs.GetArray(g_PlayIndex, row);
			buttons = row[0];
			vel[0] = row[1];
			vel[1] = row[2];
			vel[2] = row[3];
			angles[0] = row[4];
			angles[1] = row[5];
			angles[2] = 0.0;
			impulse = 0;
			seed = g_PlayIndex;
			mouse[0] = 0;
			mouse[1] = 0;
			if (g_HealthReset && IsPlayerAlive(client))
			{
				SetEntityHealth(client, PLAY_HEALTH);
			}
			g_PlayIndex++;
			return Plugin_Changed;
		}

		EndPlay();
	}

	// Outside a run the bot stands still and looks along the start angles.
	buttons = 0;
	impulse = 0;
	vel[0] = 0.0;
	vel[1] = 0.0;
	vel[2] = 0.0;
	if (g_HaveStart)
	{
		angles[0] = g_StartAng[0];
		angles[1] = g_StartAng[1];
		angles[2] = 0.0;
	}
	seed = 0;
	mouse[0] = 0;
	mouse[1] = 0;
	return Plugin_Changed;
}

void LogState(int index)
{
	if (g_Log == null)
	{
		return;
	}

	float pos[3], vel[3], ang[3], rpos[3];
	GetClientAbsOrigin(g_Bot, pos);
	GetEntPropVector(g_Bot, Prop_Data, "m_vecAbsVelocity", vel);
	GetClientEyeAngles(g_Bot, ang);

	int clip = -1;
	int weapon = GetPlayerWeaponSlot(g_Bot, 0);
	if (weapon != -1)
	{
		clip = GetEntProp(weapon, Prop_Send, "m_iClip1");
	}

	int rockets = 0;
	int ent = -1;
	while ((ent = FindEntityByClassname(ent, "tf_projectile_rocket")) != -1)
	{
		if (rockets == 0)
		{
			GetEntPropVector(ent, Prop_Data, "m_vecAbsOrigin", rpos);
		}
		rockets++;
	}

	// index tick | pos xyz | vel xyz | pitch yaw | flags health clip |
	// rockets, first rocket xyz | max speed, round state
	g_Log.WriteLine("%d %d %08X %08X %08X %08X %08X %08X %08X %08X %X %d %d %d %08X %08X %08X %08X %d",
		index, GetGameTickCount(),
		pos[0], pos[1], pos[2],
		vel[0], vel[1], vel[2],
		ang[0], ang[1],
		GetEntityFlags(g_Bot), GetClientHealth(g_Bot), clip,
		rockets, rpos[0], rpos[1], rpos[2],
		GetEntPropFloat(g_Bot, Prop_Data, "m_flMaxspeed"), view_as<int>(GameRules_GetRoundState()));
}

// Records when each timer-driven map entity will next act, so that the phase
// of map timers relative to the start of a run is visible in the summary.
void LogMapTimers()
{
	char line[400];
	int len = FormatEx(line, sizeof(line), "run %d map timers at tick %d:", g_Trial, GetGameTickCount());
	static const char classes[][] = { "trigger_hurt", "func_movelinear" };
	for (int c = 0; c < sizeof(classes); c++)
	{
		int ent = -1;
		while ((ent = FindEntityByClassname(ent, classes[c])) != -1 && len < sizeof(line) - 80)
		{
			float pos[3];
			GetEntPropVector(ent, Prop_Data, "m_vecAbsOrigin", pos);
			len += FormatEx(line[len], sizeof(line) - len, " %s#%d next_think=%d pos=%08X,%08X,%08X",
				classes[c], ent, GetEntProp(ent, Prop_Data, "m_nNextThinkTick"), pos[0], pos[1], pos[2]);
		}
	}
	Summary("%s", line);
}

void EndPlay()
{
	int ms = GetSysTickCount() - g_PlayStartMs;
	float pos[3];
	GetClientAbsOrigin(g_Bot, pos);
	Summary("trial %d input=%s start_tick=%d ticks=%d real_ms=%d round_ok=%d finished=%d finish_ticks=%d min_dist=%f final=%08X %08X %08X (%f %f %f)",
		g_Trial, g_TrialInput, g_PlayStartTick, g_PlayIndex, ms, g_RoundOk ? 1 : 0,
		g_Finished ? 1 : 0, g_Finished ? g_PlayIndex : -1, g_MinDist,
		pos[0], pos[1], pos[2], pos[0], pos[1], pos[2]);
	if (g_AlignRegen && g_LogTicks)
	{
		Summary("run %d resupply refills aligned=%d unmatched=%d", g_Trial, g_RegenAligned, g_RegenUnmatched);
	}
	g_AlignRegen = false;
	delete g_Log;
	g_Log = null;
	g_State = State_Gap;
	g_Counter = 0;
}

// ---------------------------------------------------------------------------
// End of job
// ---------------------------------------------------------------------------

void Summary(const char[] format, any ...)
{
	char line[640];
	VFormat(line, sizeof(line), format, 2);
	if (g_LogTicks)
	{
		PrintToServer("[rjb] %s", line);
	}
	if (g_Summary != null)
	{
		g_Summary.WriteLine("%s", line);
		g_Summary.Flush();
	}
}

void Finish()
{
	Summary("done");
	CloseJob();
}

void Fail(const char[] reason)
{
	Summary("error %s", reason);
	CloseJob();
}

void CloseJob()
{
	delete g_Log;
	g_Log = null;
	delete g_Summary;
	g_Summary = null;
	g_State = State_Idle;
	g_JobActive = false;
	g_AlignRegen = false;

	ConVar ts = FindConVar("host_timescale");
	if (ts != null)
	{
		ts.SetFloat(1.0);
	}
	if (g_QuitWhenDone)
	{
		ServerCommand("quit");
	}
}

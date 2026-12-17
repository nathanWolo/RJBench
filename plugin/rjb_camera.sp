// rjb_camera.sp - a watchable camera for recording demos of RJBench runs
//
// Load this next to rjb_replay.smx when recording a SourceTV demo. It adds a second bot,
// rjb_camera, on the runner's team, and moves it every tick after the runner has moved. The
// camera bot cannot move by itself, collide, take damage or be seen. Spectate it in first person:
//
//     spec_player rjb_camera
//     spec_mode 4
//
// With a camera path (planned offline by harness/camera_path.py) in
// tf/addons/sourcemod/data/rjb/camera_path.txt, the camera follows the path:
//   - mode=first-person: at the runner's eyes, with the path's view angles, which follow the
//     direction of travel and look exactly where the runner aimed on each tick a rocket is fired;
//   - mode=follow: a chase camera at the path's positions and angles, with the runner visible.
// The path is matched to the run by the run's first input, so it starts on the run's first tick.
//
// Without a path, or before and after the run, the camera sits at the runner's eyes and turns
// towards the direction of travel as it goes. Settings for that (console variables):
//     rjb_camera_turn         0.15  fraction of the way the view turns each tick
//     rjb_camera_min_speed    150   horizontal speed below which the view holds its direction
//     rjb_camera_pitch        10    base pitch, degrees (positive looks down)
// and, in every mode but follow:
//     rjb_camera_hide_runner  1     hide the runner's model, so it does not block the camera
//
// The camera only reads the runner; it never changes the runner's inputs or state. Compile it
// like rjb_replay.sp (spcomp64 rjb_camera.sp) and copy rjb_camera.smx into
// tf/addons/sourcemod/plugins/ for the recording. It prints "rjb_camera:" lines to the console.

#include <sourcemod>
#include <sdktools>
#include <tf2>
#include <tf2_stocks>

#pragma semicolon 1
#pragma newdecls required

#define TELEPORT_JUMP 300.0
#define PATH_FILE     "data/rjb/camera_path.txt"

public Plugin myinfo =
{
	name = "RJBench camera",
	author = "RJBench",
	description = "Camera bot for watchable demos of RJBench runs",
	version = "0.2.0",
	url = ""
};

int g_Runner = 0;
int g_Camera = 0;
bool g_Requested = false;
bool g_HaveView = false;
float g_View[3];
float g_LastPos[3];

// Planned path.
ArrayList g_Path = null;       // rows of x y z pitch yaw
bool g_Follow = false;          // mode=follow, else first-person
int g_StartButtons;
float g_StartRow[5];            // forwardmove sidemove upmove pitch yaw of the run's first input
bool g_Playing = false;
int g_Index = 0;

ConVar g_HideRunner;
ConVar g_Turn;
ConVar g_MinSpeed;
ConVar g_Pitch;

public void OnPluginStart()
{
	g_HideRunner = CreateConVar("rjb_camera_hide_runner", "1", "Hide the runner's model (not in follow mode)");
	g_Turn = CreateConVar("rjb_camera_turn", "0.15", "Fraction of the turn towards the travel direction per tick");
	g_MinSpeed = CreateConVar("rjb_camera_min_speed", "150", "Horizontal speed below which the view holds");
	g_Pitch = CreateConVar("rjb_camera_pitch", "10", "Base pitch in degrees");
	PrintToServer("rjb_camera: loaded");
}

public void OnMapStart()
{
	g_Runner = 0;
	g_Camera = 0;
	g_Requested = false;
	g_HaveView = false;
	g_Playing = false;
	g_Index = 0;
	LoadPath();
}

void LoadPath()
{
	delete g_Path;
	g_Path = null;
	char path[PLATFORM_MAX_PATH];
	BuildPath(Path_SM, path, sizeof(path), PATH_FILE);
	File f = OpenFile(path, "r");
	if (f == null)
	{
		PrintToServer("rjb_camera: no camera path; following the direction of travel");
		return;
	}
	g_Path = new ArrayList(5);
	char line[256];
	char parts[7][32];
	while (f.ReadLine(line, sizeof(line)))
	{
		TrimString(line);
		if (line[0] == '\0')
		{
			continue;
		}
		if (line[0] == '#')
		{
			g_Follow = StrContains(line, "mode=follow") != -1;
			continue;
		}
		int n = ExplodeString(line, " ", parts, sizeof(parts), sizeof(parts[]));
		if (StrEqual(parts[0], "start") && n >= 7)
		{
			g_StartButtons = StringToInt(parts[1]);
			for (int k = 0; k < 5; k++)
			{
				g_StartRow[k] = StringToFloat(parts[k + 2]);
			}
			continue;
		}
		if (n >= 5)
		{
			float row[5];
			for (int k = 0; k < 5; k++)
			{
				row[k] = StringToFloat(parts[k]);
			}
			g_Path.PushArray(row);
		}
	}
	delete f;
	PrintToServer("rjb_camera: camera path with %d ticks, mode %s", g_Path.Length, g_Follow ? "follow" : "first-person");
}

public void OnClientDisconnect(int client)
{
	if (client == g_Runner)
	{
		g_Runner = 0;
	}
	if (client == g_Camera)
	{
		g_Camera = 0;
	}
}

int FindBotNamed(const char[] wanted)
{
	char name[MAX_NAME_LENGTH];
	for (int i = 1; i <= MaxClients; i++)
	{
		if (IsClientInGame(i) && IsFakeClient(i) && !IsClientSourceTV(i) && !IsClientReplay(i))
		{
			GetClientName(i, name, sizeof(name));
			if (StrEqual(name, wanted))
			{
				return i;
			}
		}
	}
	return 0;
}

void SetCvar(const char[] name, int value)
{
	ConVar cv = FindConVar(name);
	if (cv != null)
	{
		cv.SetInt(value);
	}
}

void Hide(int client)
{
	SetEntityRenderMode(client, RENDER_NONE);
	for (int slot = 0; slot < 6; slot++)
	{
		int weapon = GetPlayerWeaponSlot(client, slot);
		if (weapon != -1)
		{
			SetEntityRenderMode(weapon, RENDER_NONE);
		}
	}
}

float WrapDegrees(float a)
{
	while (a > 180.0)
	{
		a -= 360.0;
	}
	while (a < -180.0)
	{
		a += 360.0;
	}
	return a;
}

public void OnGameFrame()
{
	if (g_Runner == 0)
	{
		g_Runner = FindBotNamed("rjb_runner");
	}
	if (g_Runner != 0 && !g_Requested && GetClientTeam(g_Runner) >= 2)
	{
		// Two bots on one team must not be rebalanced onto different teams.
		SetCvar("mp_autoteambalance", 0);
		SetCvar("mp_teams_unbalance_limit", 0);
		ServerCommand("bot -team %s -class soldier -name rjb_camera",
			GetClientTeam(g_Runner) == view_as<int>(TFTeam_Blue) ? "blue" : "red");
		g_Requested = true;
		PrintToServer("rjb_camera: runner is client %d; adding the camera bot", g_Runner);
	}
	if (g_Camera == 0 && g_Requested)
	{
		g_Camera = FindBotNamed("rjb_camera");
		if (g_Camera != 0)
		{
			PrintToServer("rjb_camera: camera is client %d", g_Camera);
		}
	}
	if (g_Camera != 0 && IsClientInGame(g_Camera) && IsPlayerAlive(g_Camera))
	{
		SetEntityMoveType(g_Camera, MOVETYPE_NOCLIP);
		SetEntProp(g_Camera, Prop_Data, "m_takedamage", 0);
		SetEntProp(g_Camera, Prop_Send, "m_CollisionGroup", 2);   // debris: collides with nothing that matters
		Hide(g_Camera);
		if (g_Runner != 0 && GetClientTeam(g_Camera) != GetClientTeam(g_Runner))
		{
			ChangeClientTeam(g_Camera, GetClientTeam(g_Runner));
		}
	}
	if (g_Runner != 0 && IsClientInGame(g_Runner) && g_HideRunner.BoolValue && !(g_Path != null && g_Follow))
	{
		Hide(g_Runner);
	}
}

bool IsFirstInput(int buttons, const float vel[3], const float angles[3])
{
	return buttons == g_StartButtons
		&& FloatAbs(vel[0] - g_StartRow[0]) < 0.01 && FloatAbs(vel[1] - g_StartRow[1]) < 0.01
		&& FloatAbs(angles[0] - g_StartRow[3]) < 0.001 && FloatAbs(WrapDegrees(angles[1] - g_StartRow[4])) < 0.001;
}

// The view used without a path: at the eyes, turning towards the direction of travel.
void TravelView(const float pos[3], const float velocity[3])
{
	float speed = SquareRoot(velocity[0] * velocity[0] + velocity[1] * velocity[1]);
	bool teleported = g_HaveView && GetVectorDistance(pos, g_LastPos) > TELEPORT_JUMP;
	if (!g_HaveView || teleported)
	{
		float eye[3];
		GetClientEyeAngles(g_Runner, eye);
		g_View[1] = speed > g_MinSpeed.FloatValue ? RadToDeg(ArcTangent2(velocity[1], velocity[0])) : eye[1];
		g_HaveView = true;
	}
	else if (speed > g_MinSpeed.FloatValue)
	{
		float target = RadToDeg(ArcTangent2(velocity[1], velocity[0]));
		g_View[1] = WrapDegrees(g_View[1] + WrapDegrees(target - g_View[1]) * g_Turn.FloatValue);
	}
	float climb = RadToDeg(ArcTangent2(velocity[2], speed > 1.0 ? speed : 1.0));
	float pitch = g_Pitch.FloatValue - climb * 0.25;
	g_View[0] = g_View[0] + (pitch - g_View[0]) * 0.2;
	g_View[2] = 0.0;
}

// After the runner has moved this tick, place the camera.
public void OnPlayerRunCmdPost(int client, int buttons, int impulse, const float vel[3], const float angles[3],
	int weapon, int subtype, int cmdnum, int tickcount, int seed, const int mouse[2])
{
	if (client != g_Runner || g_Camera == 0 || !IsClientInGame(g_Camera) || !IsPlayerAlive(g_Camera)
		|| !IsPlayerAlive(g_Runner))
	{
		return;
	}
	float pos[3], velocity[3], offset[3], still[3];
	GetClientAbsOrigin(g_Runner, pos);
	GetEntPropVector(g_Runner, Prop_Data, "m_vecAbsVelocity", velocity);
	GetEntPropVector(g_Runner, Prop_Data, "m_vecViewOffset", offset);

	if (g_Path != null && !g_Playing && g_Index == 0 && IsFirstInput(buttons, vel, angles))
	{
		g_Playing = true;
		PrintToServer("rjb_camera: path started at server tick %d", GetGameTickCount());
	}
	if (g_Playing && g_Index >= g_Path.Length)
	{
		g_Playing = false;
		PrintToServer("rjb_camera: path ended at server tick %d", GetGameTickCount());
	}

	if (g_Playing)
	{
		float row[5];
		g_Path.GetArray(g_Index, row);
		g_Index++;
		g_View[0] = row[3];
		g_View[1] = row[4];
		g_View[2] = 0.0;
		g_HaveView = true;
		if (g_Follow)
		{
			float cam[3], none[3];
			cam[0] = row[0];
			cam[1] = row[1];
			cam[2] = row[2];
			TeleportEntity(g_Camera, cam, g_View, still);
			SetEntPropVector(g_Camera, Prop_Data, "m_vecViewOffset", none);
		}
		else
		{
			TeleportEntity(g_Camera, pos, g_View, still);
			SetEntPropVector(g_Camera, Prop_Data, "m_vecViewOffset", offset);
		}
	}
	else
	{
		TravelView(pos, velocity);
		TeleportEntity(g_Camera, pos, g_View, still);
		SetEntPropVector(g_Camera, Prop_Data, "m_vecViewOffset", offset);
	}
	g_LastPos = pos;

	if (GetGameTickCount() % 500 == 0)
	{
		float cam[3], camAng[3];
		GetClientAbsOrigin(g_Camera, cam);
		GetClientEyeAngles(g_Camera, camAng);
		PrintToServer("rjb_camera: tick %d path row %d runner %.0f %.0f %.0f camera %.0f %.0f %.0f view %.1f %.1f",
			GetGameTickCount(), g_Playing ? g_Index - 1 : -1, pos[0], pos[1], pos[2], cam[0], cam[1], cam[2],
			camAng[0], camAng[1]);
	}
}

// The camera bot does nothing but look where it is told.
public Action OnPlayerRunCmd(int client, int &buttons, int &impulse, float vel[3], float angles[3], int &weapon,
	int &subtype, int &cmdnum, int &tickcount, int &seed, int mouse[2])
{
	if (client != g_Camera || g_Camera == 0)
	{
		return Plugin_Continue;
	}
	buttons = 0;
	impulse = 0;
	vel[0] = 0.0;
	vel[1] = 0.0;
	vel[2] = 0.0;
	if (g_HaveView)
	{
		angles[0] = g_View[0];
		angles[1] = g_View[1];
		angles[2] = 0.0;
	}
	return Plugin_Changed;
}

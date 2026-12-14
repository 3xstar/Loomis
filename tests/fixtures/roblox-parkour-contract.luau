-- Contract double for the authored Roblox rules. This is not Studio or a physics simulator.

local function event()
    local callbacks = {}
    local self = {}
    function self:Connect(callback)
        table.insert(callbacks, callback)
    end
    function self:Fire(...)
        for _, fn in callbacks do
            fn(...)
        end
    end
    return self
end

local function object(className)
    local self = setmetatable({
        Name = className,
        ClassName = className,
        _children = {},
    }, {
        __newindex = function(t, key, value)
            rawset(t, key, value)
            if key == "Parent" then
                value._children[t.Name] = t
            end
        end,
    })
    function self:FindFirstChild(name)
        return self._children[name]
    end
    return self
end

local Instance = {new = object}
local Vector3 = {new = function(x, y, z) return {x, y, z} end}
local Vector2 = {new = function(x, y) return {x, y} end}
local UDim2 = {new = function(...) return {...} end}
local Color3 = {fromRGB = function(...) return {...} end}
local task = {spawn = function(fn, ...) fn(...) end}

local function makePlayer()
    local player = object("Player")
    local gui = object("PlayerGui")
    gui.Parent = player
    function player:WaitForChild(name)
        return self:FindFirstChild(name)
    end
    local attributes = {}
    player.CharacterAdded = event()
    function player:SetAttribute(name, value)
        attributes[name] = value
    end
    function player:GetAttribute(name)
        return attributes[name]
    end
    return player
end

local function exercise(install)
    local first = makePlayer()
    local second = makePlayer()
    local avatars = {}
    local players = {PlayerAdded = event(), PlayerRemoving = event()}
    function players:GetPlayers()
        return {first}
    end
    function players:GetPlayerFromCharacter(character)
        local player = avatars[character]
        return if player and player.Character == character then player else nil
    end

    local function spawn(player, health)
        local character = {Parent = {}}
        local humanoid = {Health = health or 100}
        function character:FindFirstChildOfClass(className)
            assert(className == "Humanoid")
            return humanoid
        end
        function character:WaitForChild(name)
            assert(name == "HumanoidRootPart")
            return {}
        end
        function character:PivotTo(target)
            self.pivot = target
        end
        avatars[character] = player
        player.Character = character
        player.CharacterAdded:Fire(character)
        local limb = {}
        function limb:FindFirstAncestorOfClass(className)
            assert(className == "Model")
            return character
        end
        return limb, humanoid, character
    end

    local function marker(name)
        return {CFrame = setmetatable({}, {
            __add = function(_, offset) return {marker = name, offset = offset} end,
        })}
    end
    local start = marker("start")
    local checkpointSpawn = marker("checkpoint")
    local checkpoint = {Touched = event()}
    local finish = {Touched = event()}
    local pit = {Touched = event()}
    function pit:IsA(name)
        return name == "BasePart"
    end
    local hazards = {}
    function hazards:GetChildren()
        return {pit}
    end
    local course = {
        Start = start, CheckpointSpawn = checkpointSpawn,
        Checkpoint = checkpoint, Finish = finish, Hazards = hazards,
    }
    function course:WaitForChild(name)
        return assert(self[name], name)
    end
    local workspace = {LoomisParkour = course}
    function workspace:WaitForChild(name)
        return assert(self[name], name)
    end
    local services = {Players = players, Workspace = workspace}
    local fakeGame = {}
    function fakeGame:GetService(name)
        return assert(services[name], "Unexpected service: " .. name)
    end

    install(fakeGame, Instance, Vector3, Vector2, UDim2, Color3, task)
    players.PlayerAdded:Fire(second)
    local firstLimb, firstHumanoid, firstCharacter = spawn(first)
    local secondLimb, secondHumanoid = spawn(second)
    assert(firstCharacter.pivot.marker == "start")
    assert(first.RespawnLocation == start and second.RespawnLocation == start)
    assert(first:GetAttribute("LoomisStage") == 0 and second:GetAttribute("LoomisStage") == 0)
    local scoreboard = assert(first:FindFirstChild("leaderstats")):FindFirstChild("Stage")
    assert(scoreboard.Value == 0)
    local screen = assert(first:FindFirstChild("PlayerGui"):FindFirstChild("LoomisCourseStatus"))
    local status = assert(screen:FindFirstChild("Status"))
    assert(screen.ResetOnSpawn == false and status.Text == "Reach the checkpoint")

    finish.Touched:Fire(firstLimb)
    assert(scoreboard.Value == 0 and status.Text == "Reach the checkpoint", "finish must not count before a checkpoint")
    checkpoint.Touched:Fire(firstLimb)
    assert(first:GetAttribute("LoomisStage") == 1 and scoreboard.Value == 1)
    assert(first.RespawnLocation == checkpointSpawn and second.RespawnLocation == start)
    assert(status.Text == "Checkpoint saved")
    assert(second:GetAttribute("LoomisStage") == 0, "checkpoint must be per player")
    pit.Touched:Fire(firstLimb)
    assert(firstHumanoid.Health == 0 and secondHumanoid.Health == 100)
    finish.Touched:Fire(firstLimb)
    assert(scoreboard.Value == 1, "a dead avatar must not finish")

    local newLimb, _, respawn = spawn(first)
    assert(respawn.pivot and respawn.pivot.marker == "checkpoint", "respawn must be at the saved checkpoint")
    assert(respawn.pivot.offset[2] == 3)
    finish.Touched:Fire(newLimb)
    assert(first:GetAttribute("LoomisStage") == 2 and scoreboard.Value == 2)
    checkpoint.Touched:Fire(newLimb)
    assert(scoreboard.Value == 2, "repeated touches must not erase a finish")
    assert(status.Text == "Course complete!")
    pit.Touched:Fire(newLimb)
    local _, _, afterFinish = spawn(first)
    assert(afterFinish.pivot.marker == "checkpoint" and first.RespawnLocation == checkpointSpawn)
    assert(scoreboard.Value == 2 and status.Text == "Course complete!")
    finish.Touched:Fire(secondLimb)
    assert(second:GetAttribute("LoomisStage") == 0)
    print("LOOMIS_ROBLOX_RULES_PASS")
end

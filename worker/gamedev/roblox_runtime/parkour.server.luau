-- Fixed local Loomis course rules. This script never loads remote assets or code.
local Players = game:GetService("Players")
local Workspace = game:GetService("Workspace")
local course = Workspace:WaitForChild("LoomisParkour")
local checkpoint = course:WaitForChild("Checkpoint")
local finish = course:WaitForChild("Finish")
local hazards = course:WaitForChild("Hazards")
local joined = {}

local function stageOf(player)
    return player:GetAttribute("LoomisStage") or 0
end

local function setStage(player, stage)
    player:SetAttribute("LoomisStage", stage)
    local stats = player:FindFirstChild("leaderstats")
    if not stats then
        stats = Instance.new("Folder")
        stats.Name = "leaderstats"
        stats.Parent = player
    end
    local entry = stats:FindFirstChild("Stage")
    if not entry then
        entry = Instance.new("IntValue")
        entry.Name = "Stage"
        entry.Parent = stats
    end
    entry.Value = stage
end

local function playerFromHit(hit)
    local character = hit:FindFirstAncestorOfClass("Model")
    if not character then
        return nil
    end
    local player = Players:GetPlayerFromCharacter(character)
    local humanoid = character:FindFirstChildOfClass("Humanoid")
    if not player or not humanoid or humanoid.Health <= 0 then
        return nil
    end
    return player, humanoid
end

local function register(player)
    if joined[player] then
        return
    end
    joined[player] = true
    setStage(player, 0)
    player.CharacterAdded:Connect(function(character)
        if stageOf(player) < 1 then
            return
        end
        local root = character:WaitForChild("HumanoidRootPart", 5)
        if root and player.Character == character and character.Parent then
            character:PivotTo(checkpoint.CFrame + Vector3.new(0, 3, 0))
        end
    end)
end

Players.PlayerAdded:Connect(register)
Players.PlayerRemoving:Connect(function(player)
    joined[player] = nil
end)
for _, player in Players:GetPlayers() do
    register(player)
end

checkpoint.Touched:Connect(function(hit)
    local player = playerFromHit(hit)
    if player and stageOf(player) == 0 then
        setStage(player, 1)
    end
end)

finish.Touched:Connect(function(hit)
    local player = playerFromHit(hit)
    if player and stageOf(player) == 1 then
        setStage(player, 2)
    end
end)

local function touchHazard(hit)
    local _, humanoid = playerFromHit(hit)
    if humanoid then
        humanoid.Health = 0
    end
end
for _, part in hazards:GetChildren() do
    if part:IsA("BasePart") then
        part.Touched:Connect(touchHazard)
    end
end

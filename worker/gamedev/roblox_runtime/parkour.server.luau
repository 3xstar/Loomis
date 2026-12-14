-- Fixed local Loomis course rules. This script never loads remote assets or code.
local Players = game:GetService("Players")
local Workspace = game:GetService("Workspace")
local course = Workspace:WaitForChild("LoomisParkour")
local start = course:WaitForChild("Start")
local checkpoint = course:WaitForChild("Checkpoint")
local checkpointSpawn = course:WaitForChild("CheckpointSpawn")
local finish = course:WaitForChild("Finish")
local hazards = course:WaitForChild("Hazards")
local joined = {}
local statusText = {
    [0] = "Reach the checkpoint",
    [1] = "Checkpoint saved",
    [2] = "Course complete!",
}

local function stageOf(player)
    return player:GetAttribute("LoomisStage") or 0
end

local function updateStatus(player, create)
    local gui = player:FindFirstChild("PlayerGui")
    if not gui then
        return
    end
    local screen = gui:FindFirstChild("LoomisCourseStatus")
    if not screen and create then
        screen = Instance.new("ScreenGui")
        screen.Name = "LoomisCourseStatus"
        screen.ResetOnSpawn = false
        screen.DisplayOrder = 10
        local label = Instance.new("TextLabel")
        label.Name = "Status"
        label.AnchorPoint = Vector2.new(0.5, 0)
        label.Position = UDim2.new(0.5, 0, 0, 12)
        label.Size = UDim2.new(0.8, 0, 0, 42)
        label.BackgroundColor3 = Color3.fromRGB(20, 28, 40)
        label.BackgroundTransparency = 0.1
        label.TextScaled = true
        local constraint = Instance.new("UITextSizeConstraint")
        constraint.MaxTextSize = 24
        constraint.Parent = label
        label.Parent = screen
        screen.Parent = gui
    end
    local label = screen and screen:FindFirstChild("Status")
    if label then
        local stage = stageOf(player)
        label.Text = statusText[stage] or statusText[0]
        label.TextColor3 = if stage == 2 then Color3.fromRGB(126, 255, 195) else Color3.fromRGB(240, 246, 255)
    end
end

local function setStage(player, stage)
    player:SetAttribute("LoomisStage", stage)
    player.RespawnLocation = if stage >= 1 then checkpointSpawn else start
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
    updateStatus(player, false)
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
    local function onCharacter(character)
        task.spawn(function()
            player:WaitForChild("PlayerGui", 5)
            if joined[player] then
                updateStatus(player, true)
            end
        end)
        -- Also correct an initial character that spawned before registration.
        local root = character:WaitForChild("HumanoidRootPart", 5)
        if root and joined[player] and player.Character == character and character.Parent then
            local spawn = if stageOf(player) >= 1 then checkpointSpawn else start
            character:PivotTo(spawn.CFrame + Vector3.new(0, 3, 0))
        end
    end
    player.CharacterAdded:Connect(onCharacter)
    if player.Character then
        task.spawn(onCharacter, player.Character)
    end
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

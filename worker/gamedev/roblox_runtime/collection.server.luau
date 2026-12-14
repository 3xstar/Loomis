-- Fixed rules; the generated place supplies only geometry, a title and item positions.
local Players = game:GetService("Players")
local room = workspace:WaitForChild("LoomisCollection")
local items = room:WaitForChild("Collectibles")
local exit = room:WaitForChild("Exit")
local state = {}
local itemList = items:GetChildren()

local function reset(player)
    state[player] = { taken = {}, count = 0, won = false }
    player:SetAttribute("LoomisTotal", #itemList)
    player:SetAttribute("LoomisCount", 0)
    player:SetAttribute("LoomisWon", false)
    for _, item in ipairs(itemList) do
        player:SetAttribute("Loomis_" .. item.Name, false)
    end
end

local function setup(player)
    reset(player)
    player.CharacterAdded:Connect(function()
        reset(player)
    end)
end

local function playerFromHit(hit)
    local character = hit:FindFirstAncestorOfClass("Model")
    local player = character and Players:GetPlayerFromCharacter(character)
    local humanoid = character and character:FindFirstChildOfClass("Humanoid")
    if player and player.Character == character and humanoid and humanoid.Health > 0 then
        return player
    end
end

Players.PlayerAdded:Connect(setup)
Players.PlayerRemoving:Connect(function(player)
    state[player] = nil
end)
for _, player in ipairs(Players:GetPlayers()) do
    setup(player)
end

for _, item in ipairs(itemList) do
    item.Touched:Connect(function(hit)
        local player = playerFromHit(hit)
        local entry = player and state[player]
        if not entry or entry.won or entry.taken[item] then
            return
        end
        entry.taken[item] = true
        entry.count += 1
        player:SetAttribute("Loomis_" .. item.Name, true)
        player:SetAttribute("LoomisCount", entry.count)
    end)
end

exit.Touched:Connect(function(hit)
    local player = playerFromHit(hit)
    local entry = player and state[player]
    if entry and not entry.won and entry.count == #itemList then
        entry.won = true
        player:SetAttribute("LoomisWon", true)
    end
end)

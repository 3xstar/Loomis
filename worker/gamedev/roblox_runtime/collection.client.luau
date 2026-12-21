local flatView = false
local Players = game:GetService("Players")
local RunService = game:GetService("RunService")
local player = Players.LocalPlayer
local room = workspace:WaitForChild("LoomisCollection")
local items = room:WaitForChild("Collectibles")
local title = room:WaitForChild("RoomTitle").Value
local gui = Instance.new("ScreenGui")
gui.Name = "LoomisCollectionHUD"
gui.ResetOnSpawn = false
gui.Parent = player:WaitForChild("PlayerGui")
local label = Instance.new("TextLabel")
label.AnchorPoint = Vector2.new(0.5, 0)
label.Position = UDim2.fromScale(0.5, 0.04)
label.Size = UDim2.fromScale(0.65, 0.08)
label.BackgroundColor3 = Color3.fromRGB(20, 32, 48)
label.TextColor3 = Color3.fromRGB(236, 249, 253)
label.TextScaled = true
label.Parent = gui

local function refresh()
    for _, item in ipairs(items:GetChildren()) do
        if item:IsA("BasePart") then
            item.LocalTransparencyModifier = player:GetAttribute("Loomis_" .. item.Name) and 1 or 0
        end
    end
    local count = player:GetAttribute("LoomisCount") or 0
    if player:GetAttribute("LoomisWon") then
        label.Text = "Room complete! Reset your character to replay."
    else
        local total = player:GetAttribute("LoomisTotal")
        if not total then
            label.Text = title
            return
        end
        local tail = count == total and "  •  Exit unlocked" or ""
        label.Text = string.format("%s   •   %d / %d%s", title, count, total, tail)
    end
end

local function watch(item)
    if item:IsA("BasePart") then
        player:GetAttributeChangedSignal("Loomis_" .. item.Name):Connect(refresh)
    end
end
items.ChildAdded:Connect(function(item)
    watch(item)
    refresh()
end)
for _, item in ipairs(items:GetChildren()) do
    watch(item)
end
player:GetAttributeChangedSignal("LoomisTotal"):Connect(refresh)
player:GetAttributeChangedSignal("LoomisCount"):Connect(refresh)
player:GetAttributeChangedSignal("LoomisWon"):Connect(refresh)
refresh()

RunService:BindToRenderStep("LoomisCollectionCamera", Enum.RenderPriority.Camera.Value + 1, function()
    local camera = workspace.CurrentCamera
    local character = player.Character
    local root = character and character:FindFirstChild("HumanoidRootPart")
    if not camera or not root then
        return
    end
    local focus = root.Position
    camera.CameraType = Enum.CameraType.Scriptable
    if flatView then
        camera.FieldOfView = 20
        camera.CFrame = CFrame.lookAt(focus + Vector3.new(0, 160, 0), focus, Vector3.new(0, 0, -1))
    else
        camera.CFrame = CFrame.lookAt(focus + Vector3.new(0, 40, 4), focus)
    end
    camera.Focus = CFrame.new(focus)
end)

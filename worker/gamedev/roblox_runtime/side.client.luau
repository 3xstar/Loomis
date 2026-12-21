-- Keep movement and camera aligned to the side view, including after respawn.
local player = game:GetService("Players").LocalPlayer
local run = game:GetService("RunService")
run:BindToRenderStep("LoomisSide", Enum.RenderPriority.Camera.Value + 1, function()
    local character = player.Character
    local root = character and character:FindFirstChild("HumanoidRootPart")
    local camera = workspace.CurrentCamera
    if not root or not camera then return end
    local focus = Vector3.new(root.Position.X, root.Position.Y, 0)
    camera.CameraType = Enum.CameraType.Scriptable
    camera.FieldOfView = 18
    camera.CFrame = CFrame.lookAt(focus + Vector3.new(0, 0, 85), focus)
    camera.Focus = CFrame.new(focus)
    local humanoid = character:FindFirstChildOfClass("Humanoid")
    if humanoid then
        humanoid:Move(Vector3.new(humanoid.MoveDirection.X, 0, 0), false)
    end
end)

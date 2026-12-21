void ALoomisHUD::SetupWorld()
{
    SetActorHiddenInGame(false);
    auto* View = GetWorld()->SpawnActor<ACameraActor>();
    auto* Camera = View->GetCameraComponent();
    Camera->SetProjectionMode(ECameraProjectionMode::Orthographic);
    Camera->SetOrthoWidth(2400);
    Camera->SetAspectRatio(16.f/9);
    Camera->SetConstraintAspectRatio(true);
    Camera->PostProcessSettings.bOverride_AutoExposureMethod = true;
    Camera->PostProcessSettings.AutoExposureMethod = AEM_Manual;
    Camera->PostProcessSettings.bOverride_AutoExposureApplyPhysicalCameraExposure = true;
    Camera->PostProcessSettings.AutoExposureApplyPhysicalCameraExposure = false;
    Camera->PostProcessSettings.bOverride_AutoExposureBias = true;
    Camera->PostProcessSettings.AutoExposureBias = 0;
    FRotator Rotation(Game.Collection ? -57 : -23,Game.Collection ? 0 : -9,0);
    View->SetActorLocationAndRotation(-Rotation.Vector()*4000 + FVector(0,0,Game.Collection ? 0 : -100), Rotation);
    GetOwningPlayerController()->SetViewTarget(View);
    auto* Sun = GetWorld()->SpawnActor<ADirectionalLight>();
    auto* Light = Sun->GetLightComponent();
    Light->SetMobility(EComponentMobility::Movable);
    Light->SetIntensity(8.0f);
    Sun->SetActorRotation(FRotator(-50,-35,0));
    auto* Surface = LoadObject<UMaterialInterface>(nullptr,TEXT("/Engine/EngineDebugMaterials/M_SimpleOpaque.M_SimpleOpaque"));
    auto* Mesh = LoadObject<UStaticMesh>(nullptr,TEXT("/Engine/BasicShapes/Cube.Cube"));
    auto Block = [this,Mesh,Surface](float X,float Y,float Z,float W,float H,float D,int RGB,int Tag) {
        auto* Part = NewObject<UStaticMeshComponent>(this);
        Part->SetMobility(EComponentMobility::Movable);
        Part->SetCollisionEnabled(ECollisionEnabled::NoCollision);
        Part->SetStaticMesh(Mesh);
        Part->SetWorldLocation(FVector(Z,X,Y)*2.5);
        Part->SetWorldScale3D(FVector(D,W,H)*0.025);
        Part->RegisterComponent();
        if (auto* Mat = Part->CreateDynamicMaterialInstance(0,Surface)) {
            const FColor Color((RGB>>16)&255,(RGB>>8)&255,RGB&255,255);
            Mat->SetVectorParameterValue(TEXT("Color"),FLinearColor::FromSRGBColor(Color));
        }
        if (Tag) Moving.Add(Part,Tag);
    };
    Game.CreateWorld(Block);
    SyncWorld();
}

void ALoomisHUD::SyncWorld()
{
    const FVector P(Game.PlayerAway(),Game.PlayerRight(),Game.PlayerUp());
    for (const auto& Pair : Moving) {
        auto* Part = Pair.Key;
        const int Tag = Pair.Value;
        Part->SetVisibility(Game.Visible(Tag));
        if (Tag==-1 || Tag==-4)
            Part->SetWorldLocation((P + (Tag==-4 ? FVector(-9,0,4) : FVector::ZeroVector))*2.5);
        if (Tag>0) Part->SetWorldRotation(FRotator(20,GetWorld()->GetTimeSeconds()*80,35));
    }
}

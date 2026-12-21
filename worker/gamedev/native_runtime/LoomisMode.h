#pragma once
#include "CoreMinimal.h"
#include "GameFramework/GameModeBase.h"
#include "GameFramework/HUD.h"
#include "LoomisArcade.h"
#include "LoomisMode.generated.h"

UCLASS()
class ALoomisMode : public AGameModeBase
{
    GENERATED_BODY()
public:
    ALoomisMode();
};

UCLASS()
class ALoomisHUD : public AHUD
{
    GENERATED_BODY()
public:
    virtual void BeginPlay() override;
    virtual void DrawHUD() override;
private:
    FLoomisArcade Game;
};

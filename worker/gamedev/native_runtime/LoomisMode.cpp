#include "LoomisMode.h"
#include "Engine/Canvas.h"
#include "Engine/World.h"
#include "GameFramework/PlayerController.h"
#include "InputCoreTypes.h"
#include "Modules/ModuleManager.h"

IMPLEMENT_PRIMARY_GAME_MODULE(FDefaultGameModuleImpl, LoomisGame, "LoomisGame");

ALoomisMode::ALoomisMode()
{
    HUDClass = ALoomisHUD::StaticClass();
    DefaultPawnClass = nullptr;
}

void ALoomisHUD::BeginPlay()
{
    Super::BeginPlay();
    Game.Restart();
    // @setup
}

void ALoomisHUD::DrawHUD()
{
    Super::DrawHUD();
    APlayerController* PC = GetOwningPlayerController();
    if (!Canvas || !PC) return;
    auto Key = [PC](const FKey& A, const FKey& B) { return PC->IsInputKeyDown(A) || PC->IsInputKeyDown(B) ? 1 : 0; };
    const int H = Key(EKeys::D,EKeys::Right) - Key(EKeys::A,EKeys::Left);
    const int V = Key(EKeys::S,EKeys::Down) - Key(EKeys::W,EKeys::Up);
    Game.Advance(GetWorld()->GetDeltaSeconds(), H, V, PC->IsInputKeyDown(EKeys::SpaceBar) || (!Game.Spatial && V<0), PC->IsInputKeyDown(EKeys::R));
    // @sync
    const float S = FMath::Min(Canvas->SizeX/960.f,Canvas->SizeY/540.f);
    const float L = (Canvas->SizeX - 960*S)/2;
    const float T = (Canvas->SizeY - 540*S)/2;
    if (!Game.Spatial) DrawRect(FLinearColor::Black,0,0,Canvas->SizeX,Canvas->SizeY);
    if (!Game.Spatial) Game.Paint([this,L,T,S](float X,float Y,float W,float Ht,int RGB) {
        const FColor Color((RGB>>16)&255,(RGB>>8)&255,RGB&255,255);
        DrawRect(FLinearColor::FromSRGBColor(Color),L+X*S,T+Y*S,W*S,Ht*S);
    });
    if (Game.Spatial) {
        const FLinearColor Panel(.004f,.009f,.02f);
        DrawRect(Panel,L,T,960*S,46*S);
        DrawRect(Panel,L,T+498*S,960*S,42*S);
        if (Game.Won) DrawRect(Panel,L,T+226*S,960*S,88*S);
    }
    auto Label = [this,L,T,S](const FString& Text,float X,float Y) {
        DrawText(Text,FLinearColor::White,L+X*S,T+Y*S,nullptr,1.3f*S);
    };
    Label(FString(UTF8_TO_TCHAR(Game.LevelTitle)).Left(48),24,16);
    Label(Game.Collection ? FString::Printf(TEXT("Gems   %d / %d"),Game.Collected,Game.Count)
                         : FString(Game.Reached ? TEXT("Checkpoint saved") : TEXT("Reach the green flag")),710,16);
    Label(Game.Collection ? TEXT("WASD / Arrows    Collect all gems and reach the gate     R    Restart") :
          Game.Spatial ? TEXT("WASD / Arrows    Move       Space    Jump       R    Restart") :
          TEXT("A / D    Move       Space    Jump       R    Restart"),24,508);
    if (Game.Won) Label(TEXT("Level complete!    R    Play again"),350,260);
}

// Fixed 120 Hz simulation. Units are level pixels. Both hosts read the same validated layout.
// The host supplies Collection, Cells, Blocks (x,y,w,h), Count, Goal, Spawn, Check and Box.
float X, Y, Depth, SpeedY, Accumulator;
int Ground, PickupMask, Collected, JumpBuffer, Coyote, StepDelay;
bool Reached, Won, JumpHeld, ResetHeld;

void Respawn()
{
    Depth = 0;
    SpeedY = 0;
    JumpBuffer = 0;
    Ground = Reached ? Check : 0;
    Coyote = 9;
    if (Collection) {
        X = Spawn % 20;
        Y = Spawn / 20;
    } else {
        X = Blocks[Ground*4] + Blocks[Ground*4+2]*0.5f;
        Y = Blocks[Ground*4+1];
    }
}

void Restart()
{
    Accumulator = 0;
    StepDelay = PickupMask = Collected = 0;
    Won = Reached = JumpHeld = ResetHeld = false;
    Respawn();
}

void Walk(int H, int V)
{
    if (H == 0 && V == 0) { StepDelay = 0; return; }
    if (StepDelay > 0) { --StepDelay; return; }
    int Next = ((int)Y + (H != 0 ? 0 : V))*20 + (int)X + H;
    int Cell = Cells[Next];
    if (Cell < 0) return;
    X = Next % 20;
    Y = Next / 20;
    StepDelay = 13;
    if ((Cell & PickupMask) == 0 && Cell != 0) {
        PickupMask |= Cell;
        ++Collected;
    }
    if (Next == Goal && Collected == Count) Won = true;
}

void Run(int H, int V)
{
    if (Ground >= 0) Coyote = 9;
    else if (Coyote > 0) --Coyote;
    if (JumpBuffer > 0 && Coyote > 0) {
        SpeedY = -530;
        Coyote = JumpBuffer = 0;
    }
    if (JumpBuffer > 0) --JumpBuffer;
    if (Spatial) Depth -= V * (200.0f / 120);
    float Previous = Y;
    X += H * (300.0f / 120);
    if (X < 9) X = 9;
    if (X > 951) X = 951;
    SpeedY += 1200.0f / 120;
    Y += SpeedY / 120;
    Ground = -1;
    for (int I = 0; I < Count; ++I) {
        int K = I*4;
        float Top = Blocks[K+1];
        if (Depth >= -68 && Depth <= 68 && Previous <= Top && Y >= Top && X+8 > Blocks[K] && X-8 < Blocks[K]+Blocks[K+2]) {
            Y = Top;
            SpeedY = 0;
            Ground = I;
            if (I == Check) Reached = true;
            if (I == Count-1 && Reached) Won = true;
            break;
        }
    }
    for (int I = Count; I < Total; ++I) {
        int K = I*4;
        if (Y > Blocks[K+1] && Y-24 < Blocks[K+1]+Blocks[K+3] &&
            X+8 > Blocks[K] && X-8 < Blocks[K]+Blocks[K+2]) { Respawn(); return; }
    }
    if (Y > 560) Respawn();
}

void Advance(float Delta, int H, int V, bool Jump, bool Reset)
{
    if (Reset && !ResetHeld) Restart();
    ResetHeld = Reset;
    if (Jump && !JumpHeld) JumpBuffer = 12;
    JumpHeld = Jump;
    Accumulator += Delta > 0.1f ? 0.1f : Delta;
    while (Accumulator >= 1.0f/120) {
        Accumulator -= 1.0f/120;
        if (Won) continue;
        if (Collection) Walk(H,V);
        else Run(H,V);
    }
}

void Paint()
{
    Box(0,0,960,540,0x0B1224);
    for (int I=0; I<12; ++I) Box(0,60+I*38,960,1,0x14203A);
    if (Collection) {
        for (int I=0; I<240; ++I) {
            float L = 120+(I%20)*36;
            float T = 54+(I/20)*36;
            int Tile = Cells[I];
            if (Tile < 0) {
                Box(L,T,35,35,0x263957);
                Box(L,T,35,2,0x446089);
            } else if (I == Goal) {
                Box(L+4,T+4,28,28,Collected == Count ? 0x67FFD0 : 0xDB5776);
                Box(L+10,T+10,16,16,0x0B1224);
            } else if (Tile != 0 && (PickupMask & Tile) == 0) {
                Box(L+11,T+11,14,14,0xFFBD50);
                Box(L+13,T+13,5,5,0xFFF2B0);
            }
        }
    } else {
        for (int I=0; I<Total; ++I) {
            int K = I*4;
            int Tint = I >= Count ? 0xFF5779 : I == Check ? 0x65F3B9 :
                I == Count-1 ? 0xFFBD50 : 0x60C6FF;
            Box(Blocks[K],Blocks[K+1],Blocks[K+2],Blocks[K+3],I >= Count ? 0x822846 : 0x283B5E);
            Box(Blocks[K],Blocks[K+1],Blocks[K+2],4,Tint);
            if (I == Check || I == Count-1) {
                float Pole = Blocks[K]+Blocks[K+2]*0.5f;
                Box(Pole,Blocks[K+1]-39,2,39,Tint);
                Box(Pole,Blocks[K+1]-39,18,10,Tint);
            }
        }
    }
    float Left = Collection ? 128+X*36 : X-9;
    float Top = Collection ? 60+Y*36 : Y-24;
    Box(Left,Top,18,24,0xECF6FF);
    Box(Left+3,Top+5,13,7,0x172845);
    Box(Left+11,Top+6,4,4,0x62F2D4);
    if (Won) {
        Box(0,226,960,88,0x172845);
        Box(0,226,960,3,0x67FFD0);
    }
}

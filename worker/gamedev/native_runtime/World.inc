// World coordinates: right, up, away. Tag 0 is static, positive tags are pickup bits.
void CreateWorld()
{
    if (Collection) {
        Block(0,-8,0,734,16,446,0x243550,0);
        for (int I=0; I<240; ++I) {
            float L = (I%20)*36-342, D = 198-(I/20)*36;
            if (Cells[I]<0) {
                Block(L,12,D,35,24,35,0x446489,0);
                Block(L,24,D,34,2,34,0x6593BC,0);
            } else if (I==Goal) {
                Block(L,2,D,29,4,29,0xF04A69,-2);
                Block(L,2,D,29,4,29,0x39FFAC,-3);
            } else if (Cells[I]>0) {
                Block(L,11,D,13,16,13,0xFFBD37,Cells[I]);
            }
        }
    } else {
        for (int I=0; I<Total; ++I) {
            int K = I*4;
            float W = Blocks[K+2], H = Blocks[K+3];
            float L = Blocks[K]+W*0.5f-480, T = 270-Blocks[K+1];
            int Tint = I>=Count ? 0xEC375F : I==Check ? 0x3BFFB3 : I==Count-1 ? 0xFFBD37 : 0x45CEFF;
            Block(L,T-H*0.5f,0,W,H,120,I>=Count ? 0x88223C : 0x364B74,0);
            Block(L,T-1,0,W+1,4,121,Tint,0);
            if (I==Check || I==Count-1) {
                Block(L,T+23,45,3,46,3,0xE2EAFF,0);
                Block(L+12,T+40,45,22,12,3,Tint,0);
            }
        }
    }
    Block(0,0,0,18,24,18,0xE9FCFF,-1);
    Block(0,0,0,15,7,3,0x173554,-4);
}

bool Visible(int Tag)
{
    if (Tag>0) return (PickupMask & Tag)==0;
    if (Tag==-2) return Collected<Count;
    if (Tag==-3) return Collected==Count;
    return true;
}

float PlayerRight() { return Collection ? X*36-342 : X-480; }
float PlayerUp() { return Collection ? 13 : 282-Y; }
float PlayerAway() { return Collection ? 198-Y*36 : Depth; }

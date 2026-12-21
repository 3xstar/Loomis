using UnityEngine;

// The scene owns this component. Press Play in a new empty scene for a quick preview as well.
public sealed class LoomisGame : MonoBehaviour
{
    [RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.AfterSceneLoad)]
    static void Boot()
    {
        if (Object.FindFirstObjectByType<LoomisGame>() == null)
            new GameObject("Loomis").AddComponent<LoomisGame>();
    }

    void Awake()
    {
        if (Camera.main == null)
        {
            Camera camera = new GameObject("Arcade Camera").AddComponent<Camera>();
            camera.clearFlags = CameraClearFlags.SolidColor;
            camera.backgroundColor = Color.black;
            camera.tag = "MainCamera";
        }
        Restart();
        // @setup
    }

    static int Key(KeyCode a, KeyCode b) { return Input.GetKey(a) || Input.GetKey(b) ? 1 : 0; }

    void Update()
    {
        int h = Key(KeyCode.D,KeyCode.RightArrow)-Key(KeyCode.A,KeyCode.LeftArrow);
        int v = Key(KeyCode.S,KeyCode.DownArrow)-Key(KeyCode.W,KeyCode.UpArrow);
        Advance(Time.deltaTime, h, v, Input.GetKey(KeyCode.Space) || (!Spatial && v < 0), Input.GetKey(KeyCode.R));
        // @sync
    }

    void Box(float x,float y,float width,float height,int rgb)
    {
        GUI.color = new Color32((byte)(rgb>>16),(byte)(rgb>>8),(byte)rgb,255);
        GUI.DrawTexture(new Rect(x,y,width,height),Texture2D.whiteTexture);
    }

    GUIStyle textStyle;
    void OnGUI()
    {
        if (Event.current.type != EventType.Repaint) return;
        Matrix4x4 oldMatrix = GUI.matrix;
        Color oldColor = GUI.color;
        float scale = Mathf.Min(Screen.width/960f,Screen.height/540f);
        GUI.matrix = Matrix4x4.TRS(new Vector3((Screen.width-960*scale)/2,(Screen.height-540*scale)/2,0),
                                    Quaternion.identity,new Vector3(scale,scale,1));
        if (!Spatial) Paint();
        else {
            Box(0,0,960,46,0x0B1224);
            Box(0,498,960,42,0x0B1224);
            if (Won) Box(0,226,960,88,0x172845);
        }
        GUI.color = Color.white;
        if (textStyle == null) {
            textStyle = new GUIStyle(GUI.skin.label) { fontSize = 18, richText = false };
            textStyle.normal.textColor = Color.white;
        }
        GUI.Label(new Rect(25,12,620,35),LevelTitle,textStyle);
        GUI.Label(new Rect(675,12,280,35),Collection ? "Gems   " + Collected + " / " + Count :
            Reached ? "Checkpoint saved" : "Reach the green flag",textStyle);
        GUI.Label(new Rect(25,503,910,34),Collection ? "WASD / Arrows     Collect all gems and reach the gate     R   Restart" :
            Spatial ? "WASD / Arrows    Move       Space    Jump       R    Restart" :
            "A / D    Move       Space    Jump       R    Restart",textStyle);
        if (Won) GUI.Label(new Rect(342,253,420,40),"Level complete!    R   Play again",textStyle);
        GUI.matrix = oldMatrix;
        GUI.color = oldColor;
    }

    // @layout
    // @world
    // @simulation
}

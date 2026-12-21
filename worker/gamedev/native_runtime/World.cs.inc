readonly System.Collections.Generic.List<(GameObject obj, int tag)> moving = new System.Collections.Generic.List<(GameObject, int)>();

Material blockMaterial;
void OnDestroy() { Destroy(blockMaterial); }

void SetupWorld()
{
    var view = Camera.main;
    view.orthographic = true;
    view.transform.rotation = Quaternion.Euler(Collection ? 57 : 23, Collection ? 0 : -9, 0);
    view.transform.position = -view.transform.forward * 26 + (Collection ? Vector3.zero : Vector3.down);
    view.clearFlags = CameraClearFlags.SolidColor;
    view.backgroundColor = new Color32(12,21,40,255);
    blockMaterial = new Material(Resources.Load<Shader>("Loomis"));
    CreateWorld();
    SyncWorld();
}

void Block(float x,float y,float z,float w,float h,float d,int rgb,int tag)
{
    var obj = GameObject.CreatePrimitive(PrimitiveType.Cube);
    obj.name = tag>0 ? "Gem" : tag==-1 ? "Player" : tag==-4 ? "Visor" : tag<0 ? "Exit" : "Terrain";
    obj.transform.SetParent(transform,false);
    obj.transform.localPosition = new Vector3(x,y,z)/40;
    obj.transform.localScale = new Vector3(w,h,d)/40;
    Destroy(obj.GetComponent<Collider>());
    var surface = obj.GetComponent<Renderer>();
    surface.sharedMaterial = blockMaterial;
    var properties = new MaterialPropertyBlock();
    properties.SetColor("_Color", new Color32((byte)(rgb>>16),(byte)(rgb>>8),(byte)rgb,255));
    surface.SetPropertyBlock(properties);
    if (tag!=0) moving.Add((obj,tag));
}

void SyncWorld()
{
    var view = Camera.main;
    view.orthographicSize = Mathf.Max(270,480/Mathf.Max(.1f,view.aspect))/40;
    var player = new Vector3(PlayerRight(),PlayerUp(),PlayerAway());
    foreach (var part in moving) {
        part.obj.SetActive(Visible(part.tag));
        if (part.tag==-1 || part.tag==-4)
            part.obj.transform.localPosition = (player + (part.tag==-4 ? new Vector3(0,4,-9) : Vector3.zero))/40;
        if (part.tag>0) part.obj.transform.localRotation = Quaternion.Euler(20,Time.time*80,35);
    }
}

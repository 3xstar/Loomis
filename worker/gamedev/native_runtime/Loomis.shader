Shader "Loomis/Arcade"
{
    Properties { _Color ("Tint", Color) = (1,1,1,1) }
    SubShader
    {
        Pass
        {
            CGPROGRAM
            #pragma vertex vertexMain
            #pragma fragment fragmentMain
            #include "UnityCG.cginc"
            struct Surface { float4 position : SV_POSITION; float light : TEXCOORD0; };
            fixed4 _Color;
            Surface vertexMain(appdata_base v)
            {
                Surface result;
                result.position = UnityObjectToClipPos(v.vertex);
                float3 normal = UnityObjectToWorldNormal(v.normal);
                result.light = 0.57 + dot(normal, float3(-0.16, 0.48, -0.20));
                return result;
            }
            fixed4 fragmentMain(Surface i) : SV_Target { return fixed4(_Color.rgb * i.light, 1); }
            ENDCG
        }
    }
}

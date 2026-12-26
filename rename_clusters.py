import json
from dotenv import load_dotenv
load_dotenv()

from discovery import database as db
from discovery.vision_profiler import resolve_llm_config, call_chat_json

MODE = "format_only"
BATCH_SIZE = 20

cfg_llm = resolve_llm_config()
if not cfg_llm:
    raise SystemExit("Aucune clé LLM trouvée dans .env (GEMINI_API_KEY).")
print(f"Modèle LLM utilisé : {cfg_llm['model']}")

with db.get_connection() as conn:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT c.cluster_id, c.name, c.channel_count
            FROM niche_clusters c
            WHERE c.mode = %s AND c.name LIKE '%%/%%'
            ORDER BY c.channel_count DESC
        """, (MODE,))
        clusters = cur.fetchall()

        if not clusters:
            raise SystemExit("Aucun groupe contenant '/' à renommer.")

        print(f"Groupes à renommer : {len(clusters)}")

        # Récupérer jusqu'à 8 noms de chaînes par groupe pour donner du contexte au LLM
        cluster_samples = {}
        for cid, cname, cnt in clusters:
            cur.execute("""
                SELECT ch.channel_title
                FROM niche_cluster_members m
                JOIN channels ch ON ch.channel_id = m.channel_id
                WHERE m.mode = %s AND m.cluster_id = %s
                LIMIT 8
            """, (MODE, cid))
            titles = [r[0] for r in cur.fetchall() if r[0]]
            cluster_samples[cid] = titles

        system_prompt = (
            "You are a YouTube niche & format naming expert. "
            "Given a list of clusters (each with a temporary keyword name and sample channel names), "
            "return ONLY a JSON object with a single key 'clusters' containing a list of objects:\n"
            '{"clusters": [{"cluster_id": "...", "name": "3-5 word English format name", "format_label": "2-4 word video format", "summary": "1 concise sentence in English"}]}\n'
            "Rules:\n"
            "- Write everything in clean, natural ENGLISH.\n"
            "- Do NOT use '/' in 'name'.\n"
            "- Focus on the visual format / content style (e.g. 'Minecraft Roleplay Shorts', 'What-If Animated Scenarios', 'Animated Countryball Geography').\n"
            "- Keep the exact cluster_id for each item."
        )

        updated = 0
        for i in range(0, len(clusters), BATCH_SIZE):
            batch = clusters[i:i + BATCH_SIZE]
            payload = [
                {
                    "cluster_id": cid,
                    "current_name": cname,
                    "channel_count": cnt,
                    "sample_channels": cluster_samples.get(cid, []),
                }
                for cid, cname, cnt in batch
            ]
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ]
            print(f"  Lot {i // BATCH_SIZE + 1}/{(len(clusters) + BATCH_SIZE - 1) // BATCH_SIZE} ({len(batch)} groupes)...")
            res = call_chat_json(cfg_llm, messages, max_tokens=2000, temperature=0.2)
            if not res or "clusters" not in res:
                print("    [!] Réponse invalide pour ce lot, ignoré.")
                continue

            for item in res["clusters"]:
                cid = item.get("cluster_id")
                new_name = (item.get("name") or "").strip()
                fmt_label = (item.get("format_label") or "").strip()
                summary = (item.get("summary") or "").strip()
                if not cid or not new_name:
                    continue
                cur.execute("""
                    UPDATE niche_clusters
                    SET name = %s,
                        format_label = %s,
                        summary = %s,
                        named_by = 'llm_batch'
                    WHERE mode = %s AND cluster_id = %s
                """, (new_name[:120], fmt_label[:100], summary[:300], MODE, cid))
                print(f"    -> {new_name}")
                updated += 1
            conn.commit()

print(f"\nTerminé ! {updated}/{len(clusters)} groupes renommés en anglais.")

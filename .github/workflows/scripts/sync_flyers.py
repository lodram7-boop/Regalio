        prev_hash = prev_store_state.get("last_hash")
        last_checked_day = (prev_store_state.get("last_checked") or "")[:10]
        today_day = now_iso[:10]
        page_changed = bool(digest) and not digest.startswith("err:") and digest != prev_hash

        eval_res = prev_store_state.get("last_eval") or {
            "new_flyer_detected": False,
            "estimated_next_flyer_date": None,
            "selected_flyer_images": [],
            "reason": "Bez změny na stránce",
        }

        # Gemini se volá jen při změně obsahu stránky nebo při první denní kontrole
        if GEMINI_API_KEY and (page_changed or last_checked_day != today_day):
            try:
                eval_res = evaluate_flyer_status(store, prev_store_state, summary, now_iso)
            except Exception as exc:
                eval_res["reason"] = f"Chyba vyhodnocení: {exc}"
        else:
            eval_res["new_flyer_detected"] = False
            eval_res["reason"] = "Stránka beze změny od poslední kontroly"

/* "New agent": asks for the folder name, then opens the editor on a blank agent. */

import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { PlusIcon, XIcon } from "@phosphor-icons/react";
import { Button } from "../../components";
import styles from "./edit.module.css";

const cx = (...c: (string | false | null | undefined)[]) => c.filter(Boolean).join(" ");

export function NewAgentButton() {
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const valid = /^[a-z0-9][a-z0-9_-]{0,63}$/.test(name);
  return (
    <span className={styles.addWrap}>
      <Button variant="ghost" onClick={() => setOpen(!open)}>
        <PlusIcon size={14} /> New agent
      </Button>
      {open && (
        <form className={cx(styles.menu, styles.menuRight)} onSubmit={(e) => { e.preventDefault(); if (valid) navigate(`/agents/${name}/edit`); }}>
          <div className={styles.menuHead}>
            New agent
            <button type="button" className={styles.linkBtn} onClick={() => setOpen(false)} aria-label="Close"><XIcon size={12} /></button>
          </div>
          <input className="input" autoFocus placeholder="name, like notes" value={name} onChange={(e) => setName(e.target.value.toLowerCase())} />
          <span className={styles.menuSub}>Lowercase letters, digits, - and _. It becomes the agent's folder.</span>
          <Button type="submit" variant="primary" disabled={!valid}>Continue</Button>
        </form>
      )}
    </span>
  );
}

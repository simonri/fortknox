// Port of Accounted's src/lib/transactions/giro-register.ts (banking.api.18; ported early by banking.delta.01).
/**
 * The company's giro register for readGiroCounterparty (crm#1204): its own
 * bankgiro and plusgiro (company settings and every cash account) and the
 * supplier cards that carry a giro number.
 *
 * Fortknox: the three reads are GET /transactions/giro-register
 * (lib/transactions/page-reads), each empty on its own failure. A read that
 * fails leaves its part empty, so the rows simply show what the bank sent: a
 * missing reading is never an error.
 */
import { buildGiroRegister, type GiroRegister } from "./giro-counterparty";
import { fetchGiroRegisterSource } from "./page-reads";

export async function loadGiroRegister(): Promise<GiroRegister> {
  return buildGiroRegister(await fetchGiroRegisterSource());
}

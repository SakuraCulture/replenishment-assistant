// Local lifecycle diagnostics. Only event codes and operation names, never requests or identities.
import fs from 'node:fs';
import path from 'node:path';

const safe=value=>typeof value==='string'&&/^[A-Za-z_]{1,48}$/.test(value)?value:'';
export class ConnectionJournal{
  constructor(root){this.file=path.join(root,'connection-events.jsonl');this.last=null;}
  record=(event,code='',method='')=>{
    const entry={at:new Date().toISOString(),event:safe(event),code:safe(code),method:safe(method)};
    if(this.last?.event===entry.event&&this.last.code===entry.code&&this.last.method===entry.method)return;
    this.last=entry;
    try{
      if((fs.statSync(this.file,{throwIfNoEntry:false})?.size||0)>=262144){
        fs.renameSync(this.file,this.file+'.previous');
      }
      fs.appendFileSync(this.file,JSON.stringify(entry)+'\n',{mode:0o600});
    }catch{/* A diagnostic must never block an original task. */}
  };
}

// Exclusive allow-list. No imports, submissions, downloads or preparation actions.
export const readOnly=new Set(['verifyIdentity','querySingle','warehouseOptions','queryPurchase','queryCreateOrders',
  'purchaseImportTask','purchaseTask','readPurchaseDetail','findTask','originalExportHistory']);

"""Execute actual handler validation in Node; DB integration remains a separate test suite."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest

@unittest.skipUnless(shutil.which('node'),'Node unavailable for hook validation')
class HookValidation(unittest.TestCase):
    def call(self,operation,after,before=None):
        payload={'person_id':'p','org_id':'ORG1','expected_revision':0,'expected_roles':[],
                 'idempotency_key':'key','operation':operation,'after':after,'before':before,
                 'evidence_urls':['https://example.org'],'role_decision_ref':'automatic-etl-v1'}
        code = """const fs=require('fs'),vm=require('vm');let handler;
const data=JSON.parse(process.argv[1]);
const context={routerAdd:(method,path,fn)=>{if(path==='/api/talent/apply-role-decision')handler=fn},
 $apis:{requireAdminAuth:()=>()=>{},requestInfo:()=>({data,authRecord:{id:'etl',collection:()=>({name:'users'}),getString:()=> 'admin'}})},
 $security:{sha256:()=> 'hash'},$app:{dao:()=>({findCollectionsByType:()=>[],
 runInTransaction:()=>{throw Error('unexpected transaction')}})}};
vm.runInNewContext(fs.readFileSync('pb_hooks/talent_role_apply.pb.js','utf8'),context);
console.log(JSON.stringify(handler({json:(status,body)=>({status,body})})));
"""
        result=subprocess.run(['node','-e',code,json.dumps(payload)],cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)
    def test_title_change_cannot_erase_role(self):
        self.assertEqual(self.call('change_title',{}, {'org_id':'ORG1','role_title':'Old'})['status'],400)
    def test_title_change_cannot_change_employment_fields(self):
        before={'org_id':'ORG1','role_title':'Old','year_from':2020}
        after={**before,'role_title':'New','year_from':2024}
        self.assertEqual(self.call('change_title',after,before)['status'],400)
    def test_role_org_must_match_verified_org(self):
        self.assertEqual(self.call('add_role',{'org_id':'OTHER','role_title':'Director'})['status'],400)

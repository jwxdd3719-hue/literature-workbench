const style=document.createElement("link");
style.rel="stylesheet";style.href="/desktop-assets/studio.css";document.head.append(style);
window.addEventListener("keydown",e=>parent.shortcut?.(e));
if(parent!==window){
    document.addEventListener("click",e=>{
        const a=e.target.closest("a[href]");
        if(a&&!a.getAttribute("href").startsWith("#")&&parent.navigate(a.href))e.preventDefault();
    });
    function open(e){
        const row=e.target.closest("tr[data-paper]");
        if(row&&!e.target.closest("input"))parent.navigate("/desktop/papers/"+row.dataset.paper);
    }
    document.addEventListener("dblclick",open);
    document.addEventListener("keydown",e=>{if(e.key==="Enter"&&!e.isComposing&&e.target.closest(".paper-link"))open(e)});
    if(location.hash==="#organization"){
        const org=document.querySelector("#organization");
        if(org){document.querySelector("main").hidden=true;document.body.append(org)}
    }
    document.addEventListener("dragover",e=>e.preventDefault());
    document.addEventListener("drop",e=>{
        e.preventDefault();
        const files=e.dataTransfer.files;
        if(!files.length)return;
        parent.navigate("/import");
        const f=parent.document.querySelector("dialog iframe:not([hidden])");
        const assign=()=>{const input=f.contentDocument.querySelector("#files");input.files=files;input.dispatchEvent(new Event("change"))};
        if(f.contentDocument.querySelector("#files"))assign();else f.addEventListener("load",assign,{once:true});
    });
}

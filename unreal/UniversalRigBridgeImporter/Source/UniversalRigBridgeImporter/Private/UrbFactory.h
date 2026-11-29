// Copyright Epic Games, Inc. All Rights Reserved.

#pragma once

#include "CoreMinimal.h"
#include "Factories/Factory.h"

#include "UrbFactory.generated.h"

/**
 * Brings a Universal Rig Bridge package into Unreal.
 *
 * Unreal only accepts a dropped file when some factory declares its extension,
 * so this class exists mostly to claim "urb".  The actual work (unpacking the
 * archive, importing the FBX, building the AnimSequences) is done by the
 * plugin's Python importer, which is the implementation that is tested against
 * the engine's evaluated poses.
 */
UCLASS(hidecategories = Object)
class UUrbImportFactory : public UFactory
{
	GENERATED_BODY()

public:
	UUrbImportFactory();

	//~ UFactory interface
	virtual bool FactoryCanImport(const FString& Filename) override;
	virtual UObject* FactoryCreateFile(
		UClass* InClass,
		UObject* InParent,
		FName InName,
		EObjectFlags Flags,
		const FString& Filename,
		const TCHAR* Parms,
		FFeedbackContext* Warn,
		bool& bOutOperationCanceled
	) override;
};
